"""本机按日页数账本的单测：官方 1000 页/日之后降优先级，程序必须提前知道。"""

import json

import pytest
from pypdf import PdfWriter

from app.core import app_log
from app.engine import quota
from app.engine.convert import count_pdf_pages


@pytest.fixture()
def ledger_dir(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(app_log, "LOG_DIR", log_dir)
    return log_dir


def _pdf(path, pages):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    path.write_bytes(b"")
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def test_add_accumulates_within_one_day(ledger_dir):
    assert quota.used_today() == 0
    assert quota.add(249) == 249
    assert quota.add(209) == 458
    assert quota.used_today() == 458


def test_yesterdays_numbers_do_not_leak_into_today(ledger_dir):
    quota.add(900)
    data = json.loads(quota.path().read_text(encoding="utf-8"))
    data["date"] = "2000-01-01"
    quota.path().write_text(json.dumps(data), encoding="utf-8")
    assert quota.used_today() == 0
    assert quota.add(10) == 10            # 新的一天从 0 开始，不是从 900 继续


def test_a_corrupt_ledger_degrades_to_zero_without_crashing(ledger_dir):
    quota.path().write_text("{not json", encoding="utf-8")
    assert quota.used_today() == 0
    assert quota.add(5) == 5


def test_writing_the_ledger_leaves_no_temp_file_behind(ledger_dir):
    quota.add(7)
    assert list(ledger_dir.glob("*.tmp")) == []
    assert quota.path().exists()


def test_pages_of_only_knows_pdf_and_images(tmp_path):
    """Word/PPT/Excel 本机读不出页数：宁可报「算不出」，也不要编一个数字进账本。"""
    big = _pdf(tmp_path / "a.pdf", 3)
    assert quota.pages_of(big) == 3
    assert quota.pages_of(tmp_path / "b.docx") is None
    assert quota.pages_of(tmp_path / "c.png") == 1
    broken = tmp_path / "d.pdf"
    broken.write_bytes(b"not a pdf")
    assert quota.pages_of(broken) is None          # 数不出来就交回正常流程报错
    with pytest.raises(Exception):
        count_pdf_pages(broken)


def test_unknown_files_are_counted_separately(ledger_dir, tmp_path):
    """算不出的那部分要单独交代，否则用户会以为账本是准的。"""
    docx = tmp_path / "b.docx"
    docx.write_bytes(b"x")
    pdf = _pdf(tmp_path / "a.pdf", 12)
    est = quota.estimate([pdf, docx])
    assert est.pages == 12
    assert est.unknown == 1
    assert quota.add(est.pages, unknown=est.unknown) == 12
    assert quota.used_today(unknown_only=True) == 1
