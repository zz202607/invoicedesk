from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import fitz
import pytest

from app.core.models import InvoiceType
from app.core.parser import _extract_parties, parse_pdf
from app.core.text import TextLine
from tests.pdf_factory import full_digital_lines, make_pdf


def test_full_digital_invoice(tmp_path: Path) -> None:
    path = make_pdf(tmp_path, full_digital_lines())
    invoice = parse_pdf(path)[0]

    assert invoice.invoice_type is InvoiceType.FULL_DIGITAL_NORMAL
    assert invoice.invoice_number == "26502000000000000001"
    assert invoice.invoice_date == "2026-07-30"
    assert invoice.buyer_name == "示例甲公司"
    assert invoice.seller_name == "示例乙酒店"
    assert invoice.amount_total == Decimal("1060.00")
    assert invoice.amount_net == Decimal("1000.00")
    assert invoice.tax_amount == Decimal("60.00")
    assert invoice.item_summary == "住宿费"
    assert invoice.category == "差旅费"
    assert invoice.needs_review is False
    assert invoice.confidence["amount_total"] == "high"
    assert invoice.confidence["seller_name"] == "high"
    assert invoice.confidence["invoice_number"] == "high"
    assert invoice.confidence["invoice_date"] == "high"


def test_old_vat_layout_uses_geometry_not_text_order(tmp_path: Path) -> None:
    lines = [
        (200, 30, "重庆增值税电子普通发票"),
        (430, 20, "发票代码:"),
        (470, 20, "050009900001"),
        (430, 36, "发票号码:"),
        (470, 36, "29000001"),
        (430, 52, "开票日期:"),
        (470, 52, "2026 07 15"),
        (50, 90, "名称:"),
        (108, 90, "示例甲公司"),
        (108, 104, "91500000TEST00001X"),
        (50, 300, "名称:"),
        (108, 300, "示例能源公司"),
        (108, 314, "92500000TEST00002X"),
        (20, 164, "*汽油*92号 车用汽油"),
        (400, 260, "¥100.00"),
        (550, 260, "¥13.00"),
        (60, 260, "合 计"),
        (430, 280, "(小写)"),
        (480, 280, "¥113.00"),
        (180, 280, "壹佰壹拾叁圆整"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.invoice_type is InvoiceType.VAT_ELECTRONIC
    assert invoice.invoice_number == "29000001"
    assert invoice.invoice_date == "2026-07-15"
    assert invoice.seller_name == "示例能源公司"
    assert invoice.amount_total == Decimal("113.00")
    assert invoice.amount_net == Decimal("100.00")
    assert invoice.tax_amount == Decimal("13.00")
    assert invoice.item_summary == "92号 车用汽油"
    assert invoice.category == "汽车费用"


def test_train_uses_invoice_date_not_travel_date(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票(铁路电子客票)"),
        (20, 50, "发票号码:24500000000000000001"),
        (20, 135, "2024年11月25日"),
        (430, 50, "开票日期:2024年12月02日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:"),
        (90, 305, "示例甲公司"),
        (360, 305, "统一社会信用代码:91500000TEST00001X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.invoice_type is InvoiceType.TRAIN
    assert invoice.invoice_date == "2024-12-02"
    assert invoice.amount_total == Decimal("72.00")
    assert invoice.seller_name == "中国铁路"
    assert invoice.buyer_name == "示例甲公司"
    # Column layout is unchanged: an unpaired tax ID is not borrowed for the
    # buyer, and the column-anchored name keeps its high confidence.
    assert invoice.buyer_tax_id == ""
    assert invoice.confidence["buyer_name"] == "high"
    assert invoice.item_summary == "铁路客票（示例甲站→示例乙站）"
    assert invoice.category == "差旅费"


def test_train_reads_inline_buyer_on_new_ticket_layout(tmp_path: Path) -> None:
    """Newer railway e-tickets print each label inline with its value.

    The buyer name and the tax ID sit side by side on the same row, the way
    the real page lays them out.
    """
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (330, 305, "统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.invoice_type is InvoiceType.TRAIN
    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == "91000000MA0000000X"
    assert invoice.seller_name == "中国铁路"
    # The inline fallback is free-text matching, so it stays medium; the tax
    # ID has no confidence key at all (same as the column layout).
    assert invoice.confidence["buyer_name"] == "medium"
    assert "buyer_tax_id" not in invoice.confidence
    assert invoice.amount_total == Decimal("72.00")


def test_train_inline_buyer_stops_before_tax_id_on_the_same_line(
    tmp_path: Path,
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司 统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == "91000000MA0000000X"


def test_train_inline_buyer_accepts_fullwidth_colon_and_missing_tax_id(
    tmp_path: Path,
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称：示例乙科技有限公司"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例乙科技有限公司"
    assert invoice.buyer_tax_id == ""


def test_train_inline_buyer_ignores_tax_ids_above_the_buyer_label(
    tmp_path: Path,
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (20, 200, "纳税人识别号:91000000MA0000000Y"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == ""


def test_scanned_pdf_needs_review(tmp_path: Path) -> None:
    invoice = parse_pdf(make_pdf(tmp_path, []))[0]
    assert invoice.invoice_type is InvoiceType.SCANNED
    assert invoice.needs_review is True


def test_broken_pdf_returns_error_record(tmp_path: Path) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"not a real pdf")
    invoice = parse_pdf(broken)[0]
    assert invoice.invoice_type is InvoiceType.ERROR
    assert invoice.needs_review is True


def test_multi_invoice_page_is_flagged(tmp_path: Path) -> None:
    lines = full_digital_lines() + [
        (430, 220, "发票号码:"),
        (480, 220, "26502000000000000002"),
        (410, 330, "(小写)"),
        (450, 330, "¥ 1.00"),
    ]
    records = parse_pdf(make_pdf(tmp_path, lines))
    assert len(records) == 1
    assert records[0].page_index == 0
    assert records[0].page_count == 1
    assert "页面可能包含多张发票，需人工拆分" in records[0].warnings


def test_single_right_side_party_is_seller(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票(普通发票)"),
        (430, 40, "发票号码:"),
        (480, 40, "26502000000000000003"),
        (430, 56, "开票日期:"),
        (480, 56, "2026年07月30日"),
        (310, 104, "名称:"),
        (336, 104, "示例乙酒店"),
        (310, 132, "统一社会信用代码/纳税人识别号:"),
        (440, 132, "92500000TEST00002X"),
        (20, 166, "*生产生活服务*住宿费"),
        (400, 268, "¥1000.00"),
        (550, 268, "¥60.00"),
        (60, 267, "合"),
        (100, 267, "计"),
        (50, 287, "价税合计(大写)"),
        (180, 287, "壹仟零陆拾圆整"),
        (410, 287, "(小写)"),
        (450, 287, "¥ 1060.00"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.seller_name == "示例乙酒店"
    assert "仅识别到销售方" in " ".join(invoice.warnings)


def test_special_invoice_type(tmp_path: Path) -> None:
    lines = full_digital_lines(header="电子发票(专用发票)")
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.invoice_type is InvoiceType.FULL_DIGITAL_SPECIAL


def test_toll_invoice_type(tmp_path: Path) -> None:
    lines = full_digital_lines(
        header="重庆增值税电子普通发票",
        item="*经营租赁*通行费",
        seller="示例路桥公司",
    )
    lines.append((180, 150, "车牌号"))
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.invoice_type is InvoiceType.TOLL
    assert invoice.amount_total == Decimal("1060.00")
    assert invoice.category == "汽车费用"


def test_taxi_invoice_type(tmp_path: Path) -> None:
    lines = full_digital_lines(item="*运输服务*客运服务费")
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.invoice_type is InvoiceType.TAXI
    assert invoice.category == "差旅费"


def test_ride_itinerary_is_recognised_as_non_invoice(tmp_path: Path) -> None:
    lines = [
        (162, 30, "示例出行—打车——行程单"),
        (249, 46, "AMAP ITINERARY"),
        (45, 70, "申请时间：2020-12-23"),
        (45, 90, "行程人手机号：000-0000-0000"),
        (45, 110, "共计2单行程，合计32.50元"),
        (45, 140, "序号 服务商 车型 上车时间 城市 起点 终点 金额"),
        (45, 170, "1 示例出行 快车 2020-12-01 10:00 重庆市 起点 终点 20.00元"),
        (45, 200, "2 示例出行 快车 2020-12-02 09:00 重庆市 起点 终点 12.50元"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines, name="itinerary.pdf"))[0]

    assert invoice.invoice_type is InvoiceType.ITINERARY
    assert invoice.invoice_number == ""
    assert invoice.invoice_date == "2020-12-23"
    assert invoice.amount_total == Decimal("32.50")
    assert invoice.item_summary == "打车行程单（2单行程）"
    assert invoice.category == "差旅费"
    assert invoice.needs_review is False
    assert invoice.warnings == []


def test_invoice_mentioning_itinerary_stays_an_invoice(tmp_path: Path) -> None:
    lines = full_digital_lines(item="*运输服务*客运服务费", seller="示例出行公司")
    lines.append((60, 330, "备注：行程单见附件 上车时间 2020-01-01"))
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    # Invoice markers (发票号码/电子发票) outrank the itinerary keywords.
    assert invoice.invoice_type is InvoiceType.TAXI


def test_air_itinerary_type(tmp_path: Path) -> None:
    lines = [
        (200, 20, "航空运输电子客票行程单"),
        (430, 40, "发票号码:"),
        (480, 40, "26502000000000000010"),
        (430, 56, "开票日期:"),
        (480, 56, "2026年07月30日"),
        (50, 287, "价税合计(大写)"),
        (180, 287, "伍佰圆整"),
        (410, 287, "(小写)"),
        (450, 287, "¥ 500.00"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.invoice_type is InvoiceType.AIR_ITINERARY
    assert invoice.amount_total == Decimal("500.00")
    assert invoice.needs_review is True


def test_unknown_document_is_flagged(tmp_path: Path) -> None:
    lines = [
        (20, 30, "这是一份普通说明文档，不是发票。"),
        (20, 50, "请不要把它计入报销金额。"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.invoice_type is InvoiceType.UNKNOWN
    assert invoice.needs_review is True


def test_number_without_anchor_is_medium_confidence(tmp_path: Path) -> None:
    lines = [line for line in full_digital_lines() if line[2] != "发票号码:"]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.invoice_number == "26502000000000000001"
    assert invoice.confidence["invoice_number"] == "medium"
    assert "发票号码按候选推断" in invoice.warnings


def test_scanned_image_page_is_flagged(tmp_path: Path) -> None:
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), 0)
    pixmap.clear_with(200)

    document = fitz.open()
    page = document.new_page(width=400, height=300)
    page.insert_image(fitz.Rect(10, 10, 200, 200), pixmap=pixmap)
    path = tmp_path / "scan.pdf"
    document.save(path)
    document.close()

    invoice = parse_pdf(path)[0]
    assert invoice.invoice_type is InvoiceType.SCANNED
    assert invoice.needs_review is True


def test_single_left_side_party_is_buyer(tmp_path: Path) -> None:
    lines = [
        line
        for line in full_digital_lines()
        if line[2] not in {"名称:", "示例乙酒店", "92500000TEST00002X"}
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]
    assert invoice.buyer_name == "示例甲公司"
    assert invoice.seller_name == ""
    assert invoice.confidence["seller_name"] == "low"
    assert "仅识别到一个交易方" in " ".join(invoice.warnings)
    assert invoice.needs_review is True


def test_source_pdf_is_not_modified(tmp_path: Path) -> None:
    path = make_pdf(tmp_path, full_digital_lines())
    before = path.read_bytes()
    parse_pdf(path)
    assert path.read_bytes() == before


def test_multi_page_returns_one_record_per_page(tmp_path: Path) -> None:
    path = make_pdf(tmp_path, full_digital_lines())
    document = fitz.open(path)
    document.new_page(width=800, height=450)
    document.saveIncr()
    document.close()

    records = parse_pdf(path)
    assert [record.page_index for record in records] == [0, 1]
    assert {record.page_count for record in records} == {2}
    assert [record.to_dict()["page"] for record in records] == [1, 2]


def test_lone_itinerary_keyword_stays_unknown_for_review(tmp_path: Path) -> None:
    lines = [
        (20, 30, "报销说明：打车行程单已附，上车时间以纸质为准。"),
        (20, 50, "其余说明文字，与本单无关。"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines, name="note.pdf"))[0]
    # One keyword beside 行程单 is not enough; it goes to manual review.
    assert invoice.invoice_type is InvoiceType.UNKNOWN
    assert invoice.needs_review is True


def test_incomplete_itinerary_stays_in_review(tmp_path: Path) -> None:
    lines = [
        (162, 30, "示例出行—打车——行程单"),
        (249, 46, "AMAP ITINERARY"),
        (45, 70, "行程人手机号：000-0000-0000"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines, name="trip.pdf"))[0]
    assert invoice.invoice_type is InvoiceType.ITINERARY
    assert invoice.needs_review is True
    assert invoice.invoice_date == ""
    assert invoice.amount_total is None
    assert invoice.item_summary == "打车行程单"
    assert "行程单申请时间缺失" in invoice.warnings
    assert "行程单合计金额缺失" in invoice.warnings


def test_itinerary_bi_trips_layout_and_currency_variants(tmp_path: Path) -> None:
    lines = [
        (20, 30, "示例出行行程单"),
        (20, 50, "申请时间：20200102"),
        (20, 70, "行程人手机号：000-0000-0000"),
        (20, 90, "共计5笔行程，合计￥1,234.50元"),
        (20, 110, "上车时间 2020-01-01 08:30"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines, name="trip.pdf"))[0]
    assert invoice.invoice_type is InvoiceType.ITINERARY
    assert invoice.invoice_date == "2020-01-02"
    assert invoice.amount_total == Decimal("1234.50")
    assert invoice.item_summary == "打车行程单（5单行程）"
    assert invoice.needs_review is False


def test_ride_itinerary_title_variants(tmp_path: Path) -> None:
    titled = [
        (20, 30, "示例网约车行程单"),
        (20, 50, "申请时间：20200102"),
        (20, 70, "行程人手机号：000-0000-0000"),
        (20, 90, "共计12笔行程，合计111.10元"),
        (20, 110, "上车时间 2020-01-01 08:30"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, titled, name="titled.pdf"))[0]
    assert invoice.invoice_type is InvoiceType.ITINERARY
    assert invoice.invoice_date == "2020-01-02"
    assert invoice.amount_total == Decimal("111.10")
    assert invoice.item_summary == "打车行程单（12单行程）"
    assert invoice.needs_review is False

    untitled = [
        (20, 30, "示例网约车—行程报销单"),
        (20, 50, "行程人手机号：000-0000-0000"),
        (20, 70, "共计12笔行程，合计111.10元"),
        (20, 90, "上车时间 2020-01-01 08:30"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, untitled, name="untitled.pdf"))[0]
    # Without the 行程单 title it stays UNKNOWN and goes to manual review.
    assert invoice.invoice_type is InvoiceType.UNKNOWN
    assert invoice.needs_review is True


def test_itinerary_markers_never_outrank_invoice_or_air(tmp_path: Path) -> None:
    mixed = full_digital_lines()
    mixed.append((162, 30, "示例出行—打车——行程单"))
    invoice = parse_pdf(make_pdf(tmp_path, mixed, name="mixed.pdf"))[0]
    # Invoice markers (发票号码/电子发票) keep a real invoice an invoice even
    # when the title line reads 行程单.
    assert invoice.invoice_type is InvoiceType.FULL_DIGITAL_NORMAL

    air = [
        (200, 20, "航空运输电子客票行程单"),
        (45, 60, "行程人手机号：000-0000-0000"),
        (45, 80, "上车时间 2020-01-01 08:30"),
        (45, 100, "共计2单行程，合计32.50元"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, air, name="air.pdf"))[0]
    assert invoice.invoice_type is InvoiceType.AIR_ITINERARY


def test_single_itinerary_marker_stays_unknown(tmp_path: Path) -> None:
    lines = [
        (20, 30, "示例出行行程单"),
        (20, 50, "行程人手机号：000-0000-0000"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines, name="note.pdf"))[0]
    assert invoice.invoice_type is InvoiceType.UNKNOWN
    assert invoice.needs_review is True


@pytest.mark.parametrize(
    ("count_text", "expected_summary"),
    [
        (" 共计 12 笔行程", "打车行程单（12单行程）"),
        (" 共计 3 单行程", "打车行程单（3单行程）"),
        ("", "打车行程单"),
    ],
)
def test_itinerary_trip_count_variants(
    tmp_path: Path, count_text: str, expected_summary: str
) -> None:
    lines = [
        (20, 30, "示例出行行程单"),
        (20, 50, "申请时间：2020-12-23"),
        (20, 70, "行程人手机号：000-0000-0000"),
        (20, 90, f"合计32.50元{count_text}"),
        (20, 110, "上车时间 2020-01-01 08:30"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines, name="count.pdf"))[0]
    assert invoice.invoice_type is InvoiceType.ITINERARY
    assert invoice.invoice_date == "2020-12-23"
    assert invoice.amount_total == Decimal("32.50")
    assert invoice.item_summary == expected_summary
    assert invoice.needs_review is False


def test_train_inline_ambiguous_tax_ids_leave_tax_id_empty(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (330, 305, "统一社会信用代码:91000000MA0000000X"),
        (330, 325, "纳税人识别号:91000000MA0000000Y"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == ""


def test_train_inline_ignores_seller_tax_id(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (20, 340, "销售方名称:示例铁路运营有限公司"),
        (330, 340, "统一社会信用代码:91000000MA0000000Z"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == ""


@pytest.mark.parametrize(
    ("tail", "expected_tax_id"),
    [
        (" 纳税人识别号:91000000MA0000000Y", "91000000MA0000000Y"),
        # A seller label on the same line also owns the tax ID after it:
        # the buyer keeps only the name and never borrows the seller's ID.
        (
            " 销售方名称:示例运输有限公司 统一社会信用代码:91000000MA0000000Z",
            "",
        ),
    ],
)
def test_train_inline_buyer_stops_at_the_next_label(
    tmp_path: Path, tail: str, expected_tax_id: str
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司" + tail),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == expected_tax_id


@pytest.mark.parametrize("label_line", ["购买方名称:", "购买方名称:   "])
def test_train_inline_empty_buyer_value_stays_low(
    tmp_path: Path, label_line: str
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, label_line),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == ""
    assert invoice.buyer_tax_id == ""
    assert invoice.confidence["buyer_name"] == "low"


def test_train_inline_reads_tax_id_on_the_row_below(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (330, 325, "统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_tax_id == "91000000MA0000000X"
    assert invoice.confidence["buyer_name"] == "medium"


def test_train_inline_repeated_tax_id_counts_once(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (330, 305, "统一社会信用代码:91000000MA0000000X"),
        (330, 325, "统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_tax_id == "91000000MA0000000X"


@pytest.mark.parametrize(
    ("tax_y", "expected_tax_id"),
    [
        (345, "91000000MA0000000X"),
        (346, ""),
        (297, "91000000MA0000000X"),
        (296, ""),
    ],
)
def test_train_inline_tax_id_row_band_boundaries(
    tmp_path: Path, tax_y: int, expected_tax_id: str
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (330, tax_y, "统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_tax_id == expected_tax_id


def test_train_inline_ignores_tax_ids_far_below_the_buyer_label(
    tmp_path: Path,
) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例科技有限公司"),
        (20, 430, "备注 纳税人识别号:91000000MA0000000Y"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.buyer_tax_id == ""


def test_train_inline_buyer_strips_invisible_characters(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例\u200b科技\u200d有限公司"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例科技有限公司"
    assert invoice.confidence["buyer_name"] == "medium"

def test_train_inline_buyer_zero_width_only_stays_low(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:\u200b\u200b"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == ""
    assert invoice.buyer_tax_id == ""
    assert invoice.confidence["buyer_name"] == "low"


def test_train_inline_buyer_name_with_seller_word_is_kept(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:示例销售方科技有限公司"),
        (330, 305, "统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例销售方科技有限公司"
    assert invoice.buyer_tax_id == "91000000MA0000000X"


def test_train_inline_empty_buyer_drops_same_band_tax_id(tmp_path: Path) -> None:
    lines = [
        (200, 20, "电子发票（铁路电子客票）"),
        (20, 50, "发票号码:24500000000000000009"),
        (430, 50, "开票日期:2026年12月28日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:"),
        (330, 305, "统一社会信用代码:91000000MA0000000X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == ""
    assert invoice.buyer_tax_id == ""
    assert invoice.confidence["buyer_name"] == "low"


def test_train_inline_buyer_capture_is_capped_at_120_chars() -> None:
    # A very long single line is clipped when drawn on a page, so feed the
    # extracted line straight to the party parser.
    for length, expected in ((120, "科" * 120), (121, "")):
        lines = [
            TextLine("发票号码:24500000000000000009", 20, 50, 200, 62),
            TextLine(
                f"购买方名称:{'科' * length} 统一社会信用代码:91000000MA0000000X",
                20,
                300,
                600,
                312,
            ),
        ]
        values, confidence, _warnings = _extract_parties(
            lines, InvoiceType.TRAIN, 800
        )

        assert values["buyer_name"] == expected
        assert values["buyer_tax_id"] == ("91000000MA0000000X" if expected else "")
        assert confidence["buyer_name"] == ("medium" if expected else "low")

def test_train_column_layout_buyer_name_strips_invisible_chars(
    tmp_path: Path,
) -> None:
    lines = [
        (200, 20, "电子发票(铁路电子客票)"),
        (20, 50, "发票号码:24500000000000000001"),
        (430, 50, "开票日期:2024年12月02日"),
        (20, 165, "票价:￥72.00"),
        (90, 85, "示例甲站"),
        (412, 85, "示例乙站"),
        (20, 305, "购买方名称:"),
        (90, 305, "示例\u200b甲公司"),
        (360, 305, "统一社会信用代码:91500000TEST00001X"),
    ]
    invoice = parse_pdf(make_pdf(tmp_path, lines))[0]

    assert invoice.buyer_name == "示例甲公司"
    assert invoice.confidence["buyer_name"] == "high"
