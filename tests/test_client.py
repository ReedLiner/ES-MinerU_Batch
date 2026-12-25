import os
import time
import zipfile
from pathlib import Path

import pytest
import requests

from app.engine import client as client_mod
from app.engine.client import MineruClient
from app.engine.convert import convert_many
from app.engine.errors import MineruError, friendly_message


class FakeResp:
    def __init__(self, status=200, body=None, content=b"", headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = content
        self.text = ""
        self.headers = headers or {}

    def json(self):
        if not isinstance(self._body, dict):
            raise ValueError("no json")
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSession:
    """按顺序吐出预置响应；记录收到的请求。"""

    def __init__(self):
        self.posts: list[dict] = []
        self.gets: list[str] = []
        self.puts: list[tuple[str, bytes]] = []
        self.post_responses: list[FakeResp] = []
        self.get_responses: list[FakeResp] = []
        self.put_response = FakeResp()
        # 给按 URL 分流的下载（边完成边收割时，轮询与下载会交替发生，
        # 只能按顺序排队的 get_responses 表达不了这种交错）
        self.zip_bodies: dict[str, bytes] | None = None

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append({"url": url, "json": json, "headers": headers})
        return self.post_responses.pop(0)

    def get(self, url, **kwargs):
        self.gets.append(url)
        if self.zip_bodies and url in self.zip_bodies:
            return FakeResp(content=self.zip_bodies[url])
        return self.get_responses.pop(0)

    def put(self, url, data=None, timeout=None):
        self.puts.append((url, b"".join(data)))
        return self.put_response


def _make_zip(path: Path, files: dict[str, bytes]) -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _client(session: FakeSession, **kw) -> MineruClient:
    return MineruClient("sk-test", base="https://api.test/v4", session=session, **kw)


def test_convert_happy_path(tmp_path, monkeypatch):
    src = tmp_path / "报告.pdf"
    src.write_bytes(b"pdf-bytes")
    out_md = tmp_path / "报告.md"
    zip_bytes = _make_zip(tmp_path / "r.zip", {
        "报告/images/p1.png": b"img",
        "报告/full.md": b"# hello",
    })
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)

    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b1", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "doing"}]}}),
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://zip/1"}]}}),
        FakeResp(content=zip_bytes),
    ]

    c = _client(s)
    c.convert(src, out_md, progress=lambda m: None)

    assert out_md.read_bytes() == b"# hello"
    assert s.posts[0]["url"] == "https://api.test/v4/file-urls/batch"
    assert s.posts[0]["json"]["files"][0]["name"] == "报告.pdf"
    assert s.posts[0]["json"]["files"][0]["data_id"] == "f1"  # 不使用文件名（避免超 128 字符）
    assert s.puts == [("https://up/1", b"pdf-bytes")]
    assert s.gets[0].endswith("/extract-results/batch/b1")


def test_convert_passes_page_ranges(tmp_path):
    src = tmp_path / "big.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://zip/1"}]}}),
                       FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"x"}))]
    _client(s).convert(src, tmp_path / "out.md", page_ranges="201-400")
    assert s.posts[0]["json"]["files"][0]["page_ranges"] == "201-400"


def test_size_precheck(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "MAX_FILE_SIZE", 4)
    src = tmp_path / "big.pdf"; src.write_bytes(b"12345")
    with pytest.raises(MineruError) as ei:
        _client(FakeSession()).convert(src, tmp_path / "o.md")
    assert ei.value.code == "-60005"


def test_business_error_code(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": -60018, "msg": "quota"})]
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert ei.value.code == "-60018"


def test_auth_error(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(status=401, body={})]
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert ei.value.code == "401"


def test_poll_failed_state(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "failed", "err_msg": "bad"}]}})]
    with pytest.raises(MineruError, match="bad"):
        _client(s).convert(src, tmp_path / "o.md")


def test_poll_failed_state_is_tagged_for_chunk_retry(tmp_path):
    """服务端判定任务失败要带可识别标记，分段流程才知道这一段值得重试一次。"""
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "failed", "err_msg": "parsing failed, please try again later"}]}})]
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert ei.value.code == "SERVER_FAILED"
    assert "转换失败：MinerU 解析失败，请稍后重试" in str(ei.value)


def test_poll_timeout(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "doing"}]}})]
    with pytest.raises(MineruError) as ei:
        _client(s, timeout=0).convert(src, tmp_path / "o.md")
    assert ei.value.code == "TIMEOUT"


def test_records_dict_normalized(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": {"state": "done", "full_zip_url": "https://zip/1"}}}),
                       FakeResp(content=_make_zip(tmp_path / "z", {"x/full_markdown.md": b"ok"}))]
    _client(s).convert(src, tmp_path / "o.md")
    assert (tmp_path / "o.md").read_bytes() == b"ok"


def test_missing_full_md_in_zip(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://zip/1"}]}}),
                       FakeResp(content=_make_zip(tmp_path / "z", {"img.png": b"i"}))]
    with pytest.raises(MineruError, match="没有 Markdown"):
        _client(s).convert(src, tmp_path / "o.md")


def test_cancel_check_before_start(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md", cancel_check=lambda: True)
    assert ei.value.code == "CANCELLED"
    assert s.posts == [] and s.puts == []


def test_cancel_check_aborts_polling(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "doing"}]}})] * 10
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        return calls["n"] > 2

    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md", cancel_check=cancel_check)
    assert ei.value.code == "CANCELLED"
    assert not (tmp_path / "o.md").exists()
    assert not list(tmp_path.glob("*.zip.tmp"))


def test_is_ocr_and_language_passed(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://zip/1"}]}}),
                       FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"x"}))]
    c = MineruClient("sk-test", base="https://api.test/v4", session=s,
                     is_ocr=True, language="japan")
    c.convert(src, tmp_path / "o.md")
    assert s.posts[0]["json"]["files"][0]["is_ocr"] is True
    assert s.posts[0]["json"]["language"] == "japan"


def test_missing_source_raises_friendly_error(tmp_path):
    src = tmp_path / "不存在.pdf"
    with pytest.raises(MineruError) as ei:
        _client(FakeSession()).convert(src, tmp_path / "o.md")
    assert "无法访问" in friendly_message(ei.value)


def test_upload_oserror_becomes_mineru_error(tmp_path, monkeypatch):
    """M3：本地 OSError 归类为 LOCAL_ERROR，不进入网络重试。"""
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    puts = {"n": 0}

    def _boom(*args, **kwargs):
        puts["n"] += 1
        raise OSError("文件被占用")

    monkeypatch.setattr(s, "put", _boom)
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert ei.value.code == "LOCAL_ERROR"
    assert puts["n"] == 1  # 没有重试


def test_non_https_upload_url_rejected(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["http://insecure/1"]}})]
    with pytest.raises(MineruError, match="https"):
        _client(s).convert(src, tmp_path / "o.md")
    assert s.puts == []


def test_non_https_zip_url_rejected(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "http://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"x"})),
    ]
    with pytest.raises(MineruError, match="https"):
        _client(s).convert(src, tmp_path / "o.md")


def test_any_failed_record_fails_fast(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "full_zip_url": "https://z/1"},
        {"state": "failed", "err_msg": "boom"},
    ]}})]
    with pytest.raises(MineruError, match="boom"):
        _client(s).convert(src, tmp_path / "o.md")


def test_write_failure_becomes_mineru_error(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"x"})),
    ]
    # out_md 指向一个目录 → 写入必然失败
    out_dir = tmp_path / "已存在目录"
    out_dir.mkdir()
    with pytest.raises(MineruError, match="写入"):
        _client(s).convert(src, out_dir)


def test_convert_batch_happy_path(tmp_path):
    a = tmp_path / "a.pdf"; a.write_bytes(b"aa")
    b = tmp_path / "b.docx"; b.write_bytes(b"bb")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1"},
            {"state": "done", "full_zip_url": "https://z/2"},
        ]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"AAA"})),
        FakeResp(content=_make_zip(tmp_path / "z2", {"full.md": b"BBB"})),
    ]
    _client(s).convert_batch([(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])

    assert (tmp_path / "a.md").read_bytes() == b"AAA"
    assert (tmp_path / "b.md").read_bytes() == b"BBB"
    assert [u for u, _ in s.puts] == ["https://up/1", "https://up/2"]
    assert len(s.gets) == 3  # 1 次轮询 + 2 次下载
    assert s.posts[0]["json"]["model_version"] == "vlm"
    assert [f["name"] for f in s.posts[0]["json"]["files"]] == ["a.pdf", "b.docx"]


def test_convert_batch_failed_record_is_per_file(tmp_path):
    a = tmp_path / "a.pdf"; a.write_bytes(b"x")
    b = tmp_path / "b.pdf"; b.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1", "data_id": "f1"},
            {"state": "failed", "err_msg": "nope", "data_id": "f2"},
        ]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"AAA"})),
    ]
    # 单文件失败不应影响同批其他文件
    results = _client(s).convert_batch([(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])
    assert (tmp_path / "a.md").read_bytes() == b"AAA"
    assert results[0][2] is None
    assert "nope" in results[1][2]


def test_convert_batch_unique_data_ids(tmp_path):
    d1 = tmp_path / "d1"; d1.mkdir()
    d2 = tmp_path / "d2"; d2.mkdir()
    a = d1 / "同名.pdf"; a.write_bytes(b"a")
    b = d2 / "同名.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1", "data_id": "f1"},
            {"state": "done", "full_zip_url": "https://z/2", "data_id": "f2"},
        ]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"AAA"})),
        FakeResp(content=_make_zip(tmp_path / "z2", {"full.md": b"BBB"})),
    ]
    results = _client(s).convert_batch([(a, tmp_path / "o1.md"), (b, tmp_path / "o2.md")])
    ids = [f["data_id"] for f in s.posts[0]["json"]["files"]]
    assert len(set(ids)) == 2
    assert (tmp_path / "o1.md").read_bytes() == b"AAA"
    assert (tmp_path / "o2.md").read_bytes() == b"BBB"
    assert [e for _, _, e in results] == [None, None]


def test_convert_batch_matches_records_by_data_id(tmp_path, monkeypatch):
    """返回顺序被打乱时，仍要按 data_id 配对到正确文件（按 URL 返回对应内容）。"""
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]

    zips = {
        "https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"}),
        "https://z/2": _make_zip(tmp_path / "z2", {"full.md": b"BBB"}),
    }

    def fake_get(url, **kwargs):
        if url.endswith("/b1"):  # 轮询：故意把 b 的记录放在前面
            return FakeResp(body={"data": {"extract_result": [
                {"state": "done", "full_zip_url": "https://z/2", "data_id": "f2"},
                {"state": "done", "full_zip_url": "https://z/1", "data_id": "f1"},
                ]}})
        return FakeResp(content=zips[url])

    monkeypatch.setattr(s, "get", fake_get)
    _client(s).convert_batch([(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])
    assert (tmp_path / "a.md").read_bytes() == b"AAA"
    assert (tmp_path / "b.md").read_bytes() == b"BBB"


def test_data_id_is_short_and_ascii(tmp_path):
    """中文长文件名也不能让 data_id 触到 MinerU 的 128 字符上限。"""
    long_name = tmp_path / (("超长文件名" * 20) + ".pdf")
    long_name.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1", "data_id": "f1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"AAA"})),
    ]
    _client(s).convert_batch([(long_name, tmp_path / "o.md")])
    ids = [f["data_id"] for f in s.posts[0]["json"]["files"]]
    assert ids == ["f1"]
    assert all(len(i) <= 8 and i.isascii() for i in ids)


def test_convert_batch_size_limit(tmp_path):
    jobs = [(tmp_path / f"{i}.pdf", tmp_path / f"{i}.md") for i in range(51)]
    with pytest.raises(ValueError):
        _client(FakeSession()).convert_batch(jobs)


def test_convert_batch_cancel_before_upload(tmp_path):
    a = tmp_path / "a.pdf"; a.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1"]}})]
    with pytest.raises(MineruError) as ei:
        _client(s).convert_batch([(a, tmp_path / "a.md")], cancel_check=lambda: True)
    assert ei.value.code == "CANCELLED"
    assert s.puts == []


def test_create_batch_retries_on_network_error(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"ok"})),
    ]
    calls = {"n": 0}

    def flaky_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ConnectionError("网络抖了一下")
        s.posts.append({"url": url, "json": json, "headers": headers})
        return FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})

    monkeypatch.setattr(s, "post", flaky_post)
    _client(s).convert(src, tmp_path / "o.md")
    assert calls["n"] == 2
    assert (tmp_path / "o.md").read_bytes() == b"ok"


def test_create_batch_retry_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    calls = {"n": 0}

    def always_fail(*args, **kwargs):
        calls["n"] += 1
        raise requests.ConnectionError("断网了")

    monkeypatch.setattr(s, "post", always_fail)
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert ei.value.code == "NETWORK"
    assert calls["n"] == client_mod._RETRY_TIMES + 1


def test_download_write_failure_becomes_mineru_error(tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    (tmp_path / "o.zip.tmp").mkdir()  # 占位目录，让临时文件写入失败
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"AAA"})),
    ]
    with pytest.raises(MineruError, match="写入临时文件失败"):
        _client(s).convert(src, tmp_path / "o.md")


def test_rate_limit_backoff_with_retry_after(tmp_path, monkeypatch):
    """C2/TC8：429 按 Retry-After 退避重试后成功。"""
    sleeps: list[float] = []
    monkeypatch.setattr(client_mod, "_SLEEP", lambda s: sleeps.append(s))
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    calls = {"n": 0}

    def post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResp(status=429, headers={"Retry-After": "2"})
        s.posts.append({"url": url, "json": json, "headers": headers})
        return FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})

    monkeypatch.setattr(s, "post", post)
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"OK"})),
    ]
    _client(s).convert(src, tmp_path / "o.md")
    assert calls["n"] == 2
    assert sleeps and sleeps[0] >= 2  # 首次退避尊重 Retry-After


def test_batch_rate_limit_no_degrade(tmp_path, monkeypatch):
    """C2/TC9：批量遇 429 整批退避重试，不降级为逐个提交。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    jobs = []
    for i in range(3):
        f = tmp_path / f"{i}.docx"; f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    calls = {"n": 0}

    def post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResp(status=429, headers={"Retry-After": "1"})
        return FakeResp(body={"code": 0, "data": {
            "batch_id": "b", "file_urls": [f"https://up/{i}" for i in range(3)]}})

    monkeypatch.setattr(s, "post", post)
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": f"https://z/{i}", "data_id": f"f{i + 1}"}
            for i in range(3)]}}),
    ] + [FakeResp(content=_make_zip(tmp_path / f"z{i}", {"full.md": b"x"})) for i in range(3)]
    client = _client(s)
    results = convert_many(client, jobs)
    assert calls["n"] == 2                     # 1 次 429 + 1 次成功，而非 1+3
    assert [e for _, _, e in results] == [None, None, None]


def test_upload_5xx_retried(tmp_path, monkeypatch):
    """C2/TC10：上传 503 有退避重试。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"OK"})),
    ]
    puts = {"n": 0}

    def put(url, data=None, timeout=None):
        puts["n"] += 1
        if puts["n"] <= 2:
            return FakeResp(status=503)
        s.puts.append((url, b"".join(data)))
        return FakeResp()

    monkeypatch.setattr(s, "put", put)
    _client(s).convert(src, tmp_path / "o.md")
    assert puts["n"] == 3
    assert (tmp_path / "o.md").exists()


def test_poll_survives_transient_network_errors(tmp_path, monkeypatch):
    """H1/TC7：轮询期两次瞬断后恢复，任务照常完成。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    gets = {"n": 0}

    def flaky_get(url, **kwargs):
        gets["n"] += 1
        if gets["n"] <= 2:
            raise requests.ConnectionError("瞬断")
        if url.endswith("/b"):
            s.gets.append(url)
            return FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}})
        s.gets.append(url)
        return FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"OK"}))

    monkeypatch.setattr(s, "get", flaky_get)
    _client(s).convert(src, tmp_path / "o.md")
    assert (tmp_path / "o.md").read_bytes() == b"OK"


def test_presigned_url_redacted_in_errors(tmp_path, monkeypatch):
    """H2：预签名 URL 的 Signature 不得进入错误消息。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]

    def bad_put(url, data=None, timeout=None):
        raise requests.ConnectionError(
            "PUT failed: https://up/1?Expires=1760000000&Signature=REALSIGabc123&Key-Pair-Id=APK"

        )

    monkeypatch.setattr(s, "put", bad_put)
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert "REALSIG" not in str(ei.value)
    assert "<REDACTED>" in str(ei.value)


def test_local_permission_error_not_retried(tmp_path, monkeypatch):
    """M3：本地无权限错误不进入网络重试。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"; src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    puts = {"n": 0}

    def deny(url, data=None, timeout=None):
        puts["n"] += 1
        raise PermissionError("拒绝访问")

    monkeypatch.setattr(s, "put", deny)
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "o.md")
    assert ei.value.code == "LOCAL_ERROR"
    assert puts["n"] == 1  # 没有重试


def test_stale_tmp_files_from_a_killed_run_are_swept(tmp_path, monkeypatch):
    """上次进程被强杀留下的 .md.tmp 会永远堆在输出目录里——转换前先扫掉自己名下的。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    (tmp_path / "a.md.tmp").write_bytes(b"stale half-written md")
    (tmp_path / "a.zip.tmp").write_bytes(b"stale zip leftover")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"# fresh"})),
    ]
    _client(s).convert(src, tmp_path / "a.md")
    assert (tmp_path / "a.md").read_bytes() == b"# fresh"
    assert not (tmp_path / "a.md.tmp").exists()
    assert not (tmp_path / "a.zip.tmp").exists()


def test_extract_atomic_no_tmp_left(tmp_path):
    """M1：结果 md 原子落盘，不留 .tmp 残骸。"""
    zip_bytes = _make_zip(tmp_path / "z", {"full.md": b"# hi"})
    zp = tmp_path / "r.zip"
    zp.write_bytes(zip_bytes)
    out = tmp_path / "r.md"
    client_mod._extract_full_md(zp, out)
    assert out.read_bytes() == b"# hi"
    assert not list(tmp_path.glob("*.tmp"))


def test_html_file_uses_mineru_html_model(tmp_path):
    for name, expected in [("a.html", "MinerU-HTML"), ("b.htm", "MinerU-HTML"), ("c.pdf", "vlm")]:
        src = tmp_path / name
        src.write_bytes(b"x")
        s = FakeSession()
        s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
        s.get_responses = [FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://zip/1"}]}}),
                           FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"x"}))]
        _client(s).convert(src, tmp_path / "o.md")
        assert s.posts[0]["json"]["model_version"] == expected


# ---------- 业务错误码分类（2026-09-18 对照官方错误码表 + 真实接口实测） ----------


class StringJsonResp(FakeResp):
    """HTTP 200 但返回体是裸 JSON 字符串，不是 {code,msg} 对象。

    实测：mineru.net 触发限流时会返回 "You have exceeded the 50 files/min limit..."，
    即该接口确实会发非对象 JSON。
    """

    def json(self):
        return '"unexpected string"'


@pytest.mark.parametrize("code", ["-10001", "-60007", "-60009", "-60010"])
def test_transient_business_codes_are_retried(tmp_path, monkeypatch, code):
    """服务异常/模型不可用/队列已满/解析失败：属暂时性故障，应退避重试而不是直接放弃。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [
        FakeResp(body={"code": int(code), "msg": "server busy"}),
        FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}}),
    ]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"ok"})),
    ]
    _client(s).convert(src, tmp_path / "o.md")
    assert (tmp_path / "o.md").read_bytes() == b"ok"
    assert len(s.posts) == 2


@pytest.mark.parametrize("code", ["-60018", "-60019", "A0202", "A0211"])
def test_terminal_business_codes_never_degrade_to_single_submits(tmp_path, monkeypatch, code):
    """额度用尽/Key 失效是终态：既不重试，也绝不降级成逐个提交（那只会连发 N 次必然失败的请求）。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    jobs = []
    for i in range(3):
        f = tmp_path / f"{i}.docx"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    calls = {"n": 0}

    def deny(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        s.posts.append({"url": url, "json": json, "headers": headers})
        return FakeResp(body={"code": int(code) if code.lstrip("-").isdigit() else code, "msg": "denied"})

    monkeypatch.setattr(s, "post", deny)
    with pytest.raises(MineruError) as ei:
        convert_many(_client(s), jobs)
    assert ei.value.code != "BATCH_REJECTED"
    assert calls["n"] == 1  # 只申请过一次，没有逐个重投


def test_unsupported_extension_still_degrades_to_isolate_one_file(tmp_path, monkeypatch):
    """-60002（格式不支持）通常只怪其中一个文件：仍应降级逐个提交，让同批其它文件有机会成功。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    jobs = []
    for i in range(2):
        f = tmp_path / f"{i}.docx"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    calls = {"n": 0}

    def deny(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        s.posts.append({"url": url, "json": json, "headers": headers})
        return FakeResp(body={"code": -60002, "msg": "unsupported file type", "err_params": ["1.docx"]})

    monkeypatch.setattr(s, "post", deny)
    with pytest.raises(MineruError) as ei:
        _client(s).convert_batch(jobs)
    assert ei.value.code == "BATCH_REJECTED"
    assert calls["n"] == 1  # 降级由 convert_many 负责，这里不应自己重投


def test_non_object_json_body_raises_mineru_error(tmp_path, monkeypatch):
    """返回体不是对象时不能抛 AttributeError（客户端层必须只暴露 MineruError），且要当暂时性故障重试。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    calls = {"n": 0}

    def stringy_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        return StringJsonResp(status=200)

    monkeypatch.setattr(s, "post", stringy_post)
    with pytest.raises(MineruError):
        _client(s).convert(src, tmp_path / "o.md")
    assert calls["n"] > 1  # BAD_RESPONSE 属可重试类


def test_rate_limit_with_string_body_still_retried(tmp_path, monkeypatch):
    """实测 429 的返回体是裸字符串："You have exceeded the 50 files/min limit..."。

    限流分支必须在解析返回体之前判定，否则会因 body 不是对象而崩掉。
    """
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [
        StringJsonResp(status=429),
        FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}}),
    ]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"ok"})),
    ]
    _client(s).convert(src, tmp_path / "o.md")
    assert (tmp_path / "o.md").read_bytes() == b"ok"


def test_failed_record_error_is_friendly_chinese(tmp_path):
    """任务级 failed 的 err_msg 是英文（实测 'parsing failed, please try again later'），必须翻成人话。"""
    src = tmp_path / "a.docx"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "failed", "data_id": "f1", "err_msg": "parsing failed, please try again later"}]}}),
    ]
    results = _client(s).convert_batch([(src, tmp_path / "a.md")])
    err = results[0][2]
    assert err and "parsing failed" not in err
    assert ("稍后" in err) or ("重试" in err)


def test_unsupported_file_type_record_is_friendly(tmp_path):
    """实测 .jp2 会在任务级报 'unsupported file type'（申请链接时不报错），同样要翻成中文。"""
    src = tmp_path / "a.gif"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "failed", "data_id": "f1", "err_msg": "unsupported file type"}]}}),
    ]
    results = _client(s).convert_batch([(src, tmp_path / "a.md")])
    assert "格式不支持" in results[0][2]


# ---------- 真实进度（官方 extract_progress，实测 waiting-file→pending→running→done） ----------


def test_poll_reports_page_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    out_md = tmp_path / "a.md"
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "running", "extract_progress": {"extracted_pages": 5, "total_pages": 12}}]}}),
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"ok"})),
    ]
    msgs: list[str] = []
    _client(s).convert(src, out_md, progress=msgs.append)
    assert any("5/12" in m for m in msgs), msgs


def test_batch_poll_reports_completed_file_count(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    jobs = []
    for i in range(3):
        f = tmp_path / f"{i}.docx"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    running = [
        {"state": "running", "data_id": f"f{i}", "extract_progress": {"extracted_pages": 1, "total_pages": 4}}
        for i in (2, 3)
    ]
    s = FakeSession()
    # 边完成边收割之后，轮询与下载是交错的，只能按 URL 分流下载内容
    s.zip_bodies = {f"https://z/{i}": _make_zip(tmp_path / f"z{i}", {"full.md": b"x"}) for i in (1, 2, 3)}
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b", "file_urls": [f"https://up/{i}" for i in range(3)]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"}] + running}}),
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": f"f{i}", "full_zip_url": f"https://z/{i}"} for i in (1, 2, 3)]}}),
    ]
    msgs: list[str] = []
    results = _client(s).convert_batch(jobs, progress=msgs.append)
    assert all(err is None for _, _, err in results)
    assert any("已完成 1/3" in m for m in msgs), msgs


# ---------- extra_formats：一次转换同时产出 Word / HTML / LaTeX ----------
# 2026-09-18 实测：带 extra_formats 提交的 zip 里确实多出 full.docx、full.html、full.tex。

_SIDE_ZIP = {
    "full.md": b"# doc",
    "full.docx": b"DOCXBYTES",
    "full.tex": b"TEXBYTES",
}


def _extra_client(tmp_path, s, **kw):
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", dict(_SIDE_ZIP))),
    ]
    return _client(s, **kw)


def test_extra_formats_sent_in_payload(tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    c = _extra_client(tmp_path, s, extra_formats=["docx", "latex"])
    c.convert(src, tmp_path / "a.md")
    assert s.posts[0]["json"]["extra_formats"] == ["docx", "latex"]


def test_extra_formats_omitted_when_not_configured(tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    _extra_client(tmp_path, s).convert(src, tmp_path / "a.md")
    assert "extra_formats" not in s.posts[0]["json"]
    assert not (tmp_path / "a.docx").exists()


def test_html_source_never_requests_extra_formats(tmp_path):
    """官方文档：extra_formats 对 HTML 源文件无效，别把它塞进请求。"""
    src = tmp_path / "a.html"
    src.write_bytes(b"x")
    s = FakeSession()
    c = _extra_client(tmp_path, s, extra_formats=["docx"])
    c.convert(src, tmp_path / "a.md")
    assert "extra_formats" not in s.posts[0]["json"]
    assert s.posts[0]["json"]["model_version"] == "MinerU-HTML"


def test_convert_writes_sidecar_files(tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    c = _extra_client(tmp_path, s, extra_formats=["docx", "latex"])
    c.convert(src, tmp_path / "a.md")
    assert (tmp_path / "a.md").read_bytes() == b"# doc"
    assert (tmp_path / "a.docx").read_bytes() == b"DOCXBYTES"
    assert (tmp_path / "a.tex").read_bytes() == b"TEXBYTES"
    assert not list(tmp_path.glob("*.tmp"))  # 原子落盘，不留残骸


def test_missing_sidecar_in_zip_does_not_fail_task(tmp_path):
    """服务端没给出某个格式（zip 里只有 md）时，不能把已经成功的任务判为失败。"""
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"# only"})),
    ]
    _client(s, extra_formats=["docx"]).convert(src, tmp_path / "a.md")
    assert (tmp_path / "a.md").read_bytes() == b"# only"
    assert not (tmp_path / "a.docx").exists()


def test_convert_batch_writes_sidecars_per_file(tmp_path):
    jobs = []
    for i in range(2):
        f = tmp_path / f"{i}.pdf"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b", "file_urls": [f"https://up/{i}" for i in range(2)]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": f"f{i}", "full_zip_url": f"https://z/{i}"} for i in (1, 2)]}}),
    ] + [
        FakeResp(content=_make_zip(tmp_path / f"z{i}", {"full.md": b"m", "full.docx": b"D"})) for i in (1, 2)
    ]
    results = _client(s, extra_formats=["docx"]).convert_batch(jobs)
    assert [err for _, _, err in results] == [None, None]
    assert (tmp_path / "0.docx").read_bytes() == b"D"
    assert (tmp_path / "1.docx").read_bytes() == b"D"


def test_partial_data_ids_never_borrow_another_files_result(tmp_path):
    """复核发现：只有一部分记录带 data_id 时，位置兜底会把别人的结果塞给这个文件，
    两个文件拿到同一份 Markdown 且都报成功——这是静默写错文件，必须禁止。"""
    jobs = []
    for i in range(2):
        f = tmp_path / f"{i}.pdf"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b", "file_urls": [f"https://up/{i}" for i in range(2)]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f2", "full_zip_url": "https://z/2"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z2", {"full.md": b"SECOND"})),
    ]
    results = _client(s).convert_batch(jobs)
    assert results[0][2] == "未返回结果"                    # 不能拿 f2 的结果顶替
    assert results[1][2] is None
    assert not (tmp_path / "0.md").exists()
    assert (tmp_path / "1.md").read_bytes() == b"SECOND"


def test_positional_fallback_still_works_when_no_data_ids_at_all(tmp_path):
    """整批都没有 data_id 时（老式响应），按提交顺序兜底仍然是对的行为。"""
    jobs = []
    for i in range(2):
        f = tmp_path / f"{i}.pdf"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b", "file_urls": [f"https://up/{i}" for i in range(2)]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1"},
            {"state": "done", "full_zip_url": "https://z/2"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"ONE"})),
        FakeResp(content=_make_zip(tmp_path / "z2", {"full.md": b"TWO"})),
    ]
    results = _client(s).convert_batch(jobs)
    assert [err for _, _, err in results] == [None, None]
    assert (tmp_path / "0.md").read_bytes() == b"ONE"
    assert (tmp_path / "1.md").read_bytes() == b"TWO"


def test_extract_sidecars_raises_mineru_error_on_bad_zip(tmp_path):
    """BadZipFile 不是 OSError，以前会从副格式这一步漏出去。必须归一化成 MineruError。"""
    bad = tmp_path / "r.zip"
    bad.write_bytes(b"this is not a zip file")
    with pytest.raises(MineruError):
        client_mod._extract_sidecars(bad, tmp_path / "a.md", ["docx"])


def test_corrupt_sidecar_does_not_kill_the_rest_of_batch(tmp_path):
    """副格式写坏只该影响那一个文件，同批其它文件照常出 .md。"""
    jobs = []
    for i in range(2):
        f = tmp_path / f"{i}.pdf"
        f.write_bytes(b"x")
        jobs.append((f, tmp_path / f"{i}.md"))
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b", "file_urls": [f"https://up/{i}" for i in range(2)]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": f"f{i}", "full_zip_url": f"https://z/{i}"} for i in (1, 2)]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"ONE", "full.docx": b"D"})),
        FakeResp(content=_make_zip(tmp_path / "z2", {"full.md": b"TWO", "full.docx": b"D"})),
    ]
    real = client_mod._extract_sidecars

    def explode(zip_path, out_md, formats, progress=None):
        if Path(out_md).name == "0.md":
            return _bad_zip()
        return real(zip_path, out_md, formats, progress)

    def _bad_zip():
        import zipfile as z
        raise z.BadZipFile("bad CRC")

    monkey = client_mod
    orig = monkey._extract_sidecars
    monkey._extract_sidecars = explode
    try:
        results = _client(s, extra_formats=["docx"]).convert_batch(jobs)
    finally:
        monkey._extract_sidecars = orig
    assert results[1][2] is None                       # 第二个文件不受牵连
    assert (tmp_path / "1.md").read_bytes() == b"TWO"
    assert results[0][2] is not None                   # 坏的那个要有交代
    assert not list(tmp_path.glob("*.tmp"))            # 不留 .tmp 残骸


def test_chunked_submit_does_not_request_extra_formats(tmp_path):
    """分段任务不写副格式，就不该再请求 extra_formats（白花服务端算力）。"""
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    _extra_client(tmp_path, s, extra_formats=["docx"]).convert(
        src, tmp_path / "a.md", page_ranges="1-100", write_sidecars=False
    )
    assert "extra_formats" not in s.posts[0]["json"]


# ---------- 限流避让（官方实测：每分钟最多 50 个上传链接） ----------


def test_throttle_waits_when_minute_budget_is_used(tmp_path, monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(client_mod, "_SLEEP", slept.append)
    c = _client(FakeSession())
    c._apply_times = [100.0] * client_mod.APPLY_LIMIT      # 这一分钟已经申请满 50 个
    c._throttle_applies(1, now=130.0)                      # 30 秒后又要领 1 个
    assert slept and slept[0] > 0
    # 等待必须跨过最早那次申请的 60 秒窗口
    assert 130.0 + slept[0] >= 100.0 + client_mod.APPLY_WINDOW


def test_throttle_is_quiet_when_budget_is_free(tmp_path, monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(client_mod, "_SLEEP", slept.append)
    c = _client(FakeSession())
    c._apply_times = [100.0] * 10
    c._throttle_applies(5, now=101.0)
    assert slept == []
    assert len(c._apply_times) == 15


def test_throttle_sleeps_until_the_window_really_fits(tmp_path, monkeypatch):
    """只睡一次不够：醒来时窗口里可能仍然超额，那就是递给服务端一次真 429。"""
    slept: list[float] = []
    monkeypatch.setattr(client_mod, "_SLEEP", slept.append)
    c = _client(FakeSession())
    c._apply_times = [150.0] * 40 + [159.0] * 45      # 两波申请，睡掉旧的还剩 45
    c._throttle_applies(10, now=160.0)                # 45 + 10 仍然 > 50
    assert len(slept) >= 2, slept
    assert len(c._apply_times) <= client_mod.APPLY_LIMIT


def test_applying_upload_links_avoids_the_rate_window(tmp_path, monkeypatch):
    """限流避让必须挂在真正申请上传链接的那一步：整段逻辑挂在空处等于没有。"""
    slept: list[float] = []
    monkeypatch.setattr(client_mod, "_SLEEP", slept.append)
    a = tmp_path / "a.pdf"
    a.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z1", {"full.md": b"AAA"})),
    ]
    c = _client(s)
    c._apply_times = [time.monotonic()] * client_mod.APPLY_LIMIT   # 这一分钟已经领满
    c.convert_batch([(a, tmp_path / "a.md")])
    assert slept, "申请链接前没有避让每分钟 50 个的限流窗口"


def test_rate_limit_backoff_can_outlast_a_minute_window(tmp_path, monkeypatch):
    """429 是“每分钟限流”，重试预算只等十几秒等于白重试。"""
    slept: list[float] = []
    monkeypatch.setattr(client_mod, "_SLEEP", slept.append)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()

    def always_429(url, headers=None, json=None, timeout=None):
        s.posts.append({"url": url, "json": json, "headers": headers})
        return FakeResp(status=429)

    monkeypatch.setattr(s, "post", always_429)
    with pytest.raises(MineruError) as ei:
        _client(s).convert(src, tmp_path / "a.md")
    assert ei.value.code == "RATE_LIMIT"
    assert sum(slept) >= 60, slept


# ---------- 副格式绝不覆盖用户已有文件 ----------


def test_existing_sidecar_is_never_overwritten(tmp_path, monkeypatch):
    """报告.doc + 勾选 HTML：输出目录里可能已经有用户自己的 报告.html，绝不能被盖掉。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    (tmp_path / "a.html").write_bytes(b"USER OWN PAGE")
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"# md", "full.html": b"MINE"})),
    ]
    msgs: list[str] = []
    _client(s, extra_formats=["html"]).convert(src, tmp_path / "a.md", progress=msgs.append)
    assert (tmp_path / "a.md").read_bytes() == b"# md"          # Markdown 照常产出
    assert (tmp_path / "a.html").read_bytes() == b"USER OWN PAGE"  # 用户文件原封不动
    assert any("a.html" in m for m in msgs), msgs               # 但要告诉用户为什么少了


def test_empty_result_records_gives_up_instead_of_spinning(tmp_path, monkeypatch):
    """一条记录都没有时不能干等到 1800s 超时——那会让界面永远停在“转换中”。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": []}}) for _ in range(6)]
    with pytest.raises(MineruError):
        _client(s).convert(src, tmp_path / "a.md")
    assert len(s.gets) == client_mod._POLL_FAIL_TOLERANCE


def test_clean_stale_scratch_leaves_a_fresh_file_alone(tmp_path):
    """另一行可能正在往同一个输出路径写临时 zip（同名碰撞时用户可以选择覆盖）。
    刚写下来的临时文件不能当垃圾删掉——那会把在途任务炸成一堆看不懂的报错。"""
    (tmp_path / "a.zip.tmp").write_bytes(b"downloading...")
    (tmp_path / "a.md.tmp").write_bytes(b"half written")
    client_mod.clean_stale_scratch(tmp_path / "a.md")
    assert (tmp_path / "a.zip.tmp").exists()
    assert (tmp_path / "a.md.tmp").exists()


def test_clean_stale_scratch_sweeps_old_debris(tmp_path):
    out = tmp_path / "a.md"
    debris = [tmp_path / "a.md.tmp", tmp_path / "a.zip.tmp", tmp_path / "a.docx.tmp"]
    for p in debris:
        p.write_bytes(b"old")
        os.utime(p, (time.time() - 7200, time.time() - 7200))
    keep = tmp_path / "a.html.tmp"
    keep.write_bytes(b"fresh")
    client_mod.clean_stale_scratch(out)
    assert not any(p.exists() for p in debris)
    assert keep.exists()


def test_missing_result_zip_raises_mineru_error(tmp_path):
    """引擎对外只抛 MineruError；裸 FileNotFoundError 会绕过所有错误文案。"""
    with pytest.raises(MineruError):
        client_mod._extract_full_md(tmp_path / "gone.zip.tmp", tmp_path / "a.md")


def test_poll_keeps_waiting_once_records_have_been_seen(tmp_path, monkeypatch):
    """已经见过任务记录之后偶发空响应，不该判整批死刑：
    这批文件已经上传、已经扣额度，放弃就是白付一次钱再让用户重投。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {"batch_id": "b", "file_urls": ["https://up/1"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [{"state": "running"}]}}),
        FakeResp(body={"data": {"extract_result": []}}),
        FakeResp(body={"data": {"extract_result": []}}),
        FakeResp(body={"data": {"extract_result": []}}),
        FakeResp(body={"data": {"extract_result": [{"state": "done", "full_zip_url": "https://z/1"}]}}),
        FakeResp(content=_make_zip(tmp_path / "z", {"full.md": b"# ok"})),
    ]
    _client(s).convert(src, tmp_path / "a.md")
    assert (tmp_path / "a.md").read_bytes() == b"# ok"


# ---------- 边完成边收割（2026-10-06 实测：整批连坐把 26 个已完成的文件一起判死刑） ----------

def test_batch_harvests_each_file_as_soon_as_it_finishes(tmp_path, monkeypatch):
    """一个文件转完就该落盘，而不是等全批进终态。

    实测现场：12:33 那批 34 个文件里 26 个早就转好了，因为要等最慢的那个，
    30 分钟后整批超时，26 份 Markdown 一个都没下载，额度白扣。
    """
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.zip_bodies = {
        "https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"}),
        "https://z/2": _make_zip(tmp_path / "z2", {"full.md": b"BBB"}),
    }
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
            {"state": "running", "data_id": "f2"},
        ]}}),
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
            {"state": "done", "data_id": "f2", "full_zip_url": "https://z/2"},
        ]}}),
    ]
    results = _client(s).convert_batch([(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])

    seq = ["轮询" if u.endswith("/b1") else u.rsplit("/", 1)[-1] for u in s.gets]
    assert seq == ["轮询", "1", "轮询", "2"]      # 第一次轮询完就先下 1，不等 2
    assert (tmp_path / "a.md").read_bytes() == b"AAA"
    assert (tmp_path / "b.md").read_bytes() == b"BBB"
    assert [e for _, _, e in results] == [None, None]


def test_batch_timeout_keeps_the_files_that_finished(tmp_path, monkeypatch):
    """超时只该交代没转完的那几个：已经 done 的必须先收割，
    否则用户看到的是一整批红色，而服务端其实已经把大部分页算完了。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.zip_bodies = {"https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"})}
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
        {"state": "running", "data_id": "f2"},
    ]}})]

    results = _client(s, timeout=0).convert_batch([(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])

    assert (tmp_path / "a.md").read_bytes() == b"AAA"       # 完成的那个保住了
    assert results[0][2] is None
    assert results[1][2] and "超时" in results[1][2]         # 没完成的那个单独交代原因
    assert len([u for u in s.gets if u.endswith("/b1")]) == 1  # 超时后不再继续轮询


def test_batch_sidecar_hint_still_reaches_the_user(tmp_path, monkeypatch):
    """收割挪进轮询循环时，最容易丢的就是 progress：
    「没有覆盖你已有的 a.html」这句提示必须仍然出现在界面上。"""
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    (tmp_path / "a.html").write_bytes(b"USER OWN PAGE")     # 用户自己的文件
    s = FakeSession()
    s.zip_bodies = {"https://z/1": _make_zip(tmp_path / "z1", {
        "full.md": b"# doc", "full.html": b"GENERATED PAGE"})}
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"}]}})]
    msgs: list[str] = []
    results = _client(s, extra_formats=["html"]).convert_batch(
        [(a, tmp_path / "a.md")], progress=msgs.append)

    assert [e for _, _, e in results] == [None]
    assert (tmp_path / "a.html").read_bytes() == b"USER OWN PAGE"
    assert any("a.html" in m for m in msgs), msgs


def test_batch_logs_batch_id_and_each_files_outcome(tmp_path, monkeypatch, caplog):
    """今天最难的地方在于：日志里既没有 batch_id（事后无法回查服务端那一批），
    也说不清是哪一个文件卡住、服务端给了什么原因。"""
    import logging

    from app.core import app_log

    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    caplog.set_level(logging.INFO, logger=app_log.get().name)
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.zip_bodies = {"https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"})}
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "pending", "data_id": "f1"},
            {"state": "pending", "data_id": "f2"},
        ]}}),
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
            {"state": "failed", "data_id": "f2", "err_msg": "parsing failed"},
        ]}}),
    ]
    _client(s).convert_batch([(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "批次 b1" in text                                   # 事后能回查这一批
    assert "pending" in text and "done" in text                # 状态跃迁看得见
    assert "b.pdf" in text and "parsing failed" in text        # 哪个文件、什么原因
    assert "a.pdf" in text                                     # 成功的那件也要留痕


# ---------- 独立复核（审阅第 1/2/3/5/7 条）钉住的边界 ----------

def test_positional_fallback_refuses_a_partial_record_set(tmp_path, monkeypatch):
    """流式收割之后，"整轮都没 data_id"不再等于"这轮就是全批"。

    只回一条无 data_id 的记录时按位置兜底，会把 B 文件的 Markdown 写给 A 文件，
    而且两边都报成功——静默错文件，比报错更糟。
    """
    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.zip_bodies = {"https://z/2": _make_zip(tmp_path / "z2", {"full.md": b"BBB"})}
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "full_zip_url": "https://z/2"}]}})]   # 只回一条，且没有 data_id

    results = _client(s, timeout=0).convert_batch(
        [(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])

    assert not (tmp_path / "a.md").exists()                    # 绝不能把 BBB 写给 a
    assert [e for _, _, e in results] == ["未返回结果", "未返回结果"]


def test_download_time_does_not_eat_the_poll_timeout(tmp_path):
    """独立复核抓到第一版这条测试是假的：下载只睡 2 秒、超时表给 3 秒，
    下一轮先返回"全部完成"，带 bug 的版本照样通过。现在让下载耗时明确超过
    整张超时表——只有"下载时间不算进表"这条成立，这一批才不会被判超时。
    """
    import time as _time

    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.zip_bodies = {
        "https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"}),
        "https://z/2": _make_zip(tmp_path / "z2", {"full.md": b"BBB"}),
    }

    def slow_get(url, **kw):
        s.gets.append(url)
        if url.startswith("https://z/"):
            if url.endswith("/1"):
                _time.sleep(4.0)               # 本地下载比整张超时表还慢
            return FakeResp(content=s.zip_bodies[url])
        return s.get_responses.pop(0)

    s.get = slow_get
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]
    s.get_responses = [
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
            {"state": "running", "data_id": "f2"}]}}),
        FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
            {"state": "done", "data_id": "f2", "full_zip_url": "https://z/2"}]}}),
    ]
    results = _client(s, timeout=3).convert_batch(
        [(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])

    assert [e for _, _, e in results] == [None, None]          # 4 秒下载不该吃掉 3 秒的表
    assert (tmp_path / "b.md").read_bytes() == b"BBB"


def test_cancel_during_harvest_is_still_reported_as_cancelled(tmp_path):
    """独立复核抓到第一版这条测试也是假的：那批还留着一个未终态的文件，
    下一轮轮询开头就会抛 CANCELLED，与被测的那一行无关。
    现在让这一轮就是终态轮（全部 done）：只有收割里的 CANCELLED 能原样上抛，
    整批才会交代成"已取消"而不是"两个文件都失败"。"""
    state = {"cancel": False}
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    b = tmp_path / "b.pdf"; b.write_bytes(b"b")
    s = FakeSession()
    s.zip_bodies = {"https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"})}
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1", "https://up/2"]}})]

    def poll_then_cancel(url, **kw):
        s.gets.append(url)
        body = s.get_responses.pop(0)
        state["cancel"] = True          # 用户在这一批拿到结果后点了「放弃」
        return body

    s.get = poll_then_cancel
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"},
        {"state": "done", "data_id": "f2", "full_zip_url": "https://z/1"}]}})]

    with pytest.raises(MineruError) as ei:
        _client(s).convert_batch(
            [(a, tmp_path / "a.md"), (b, tmp_path / "b.md")],
            cancel_check=lambda: state["cancel"])
    assert ei.value.code == "CANCELLED"


def _real_pdf(path: Path, pages: int) -> Path:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def test_pages_are_booked_only_for_files_that_were_uploaded(tmp_path, monkeypatch):
    """提交阶段就被拒（额度尽/Key 失效/参数拒）时一个字节都没发出去，
    账本照样累加就会越记越虚，之后整天都在误报"你已越过 1000 页"。"""
    from app.engine import quota

    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    a = _real_pdf(tmp_path / "a.pdf", 3)
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": -60018, "msg": "quota used up"})]
    with pytest.raises(MineruError):
        _client(s).convert(a, tmp_path / "a.md")
    assert quota.used_today() == 0

    s2 = FakeSession()
    s2.zip_bodies = {"https://z/1": _make_zip(tmp_path / "z1", {"full.md": b"AAA"})}
    s2.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1"]}})]
    s2.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"}]}})]
    _client(s2).convert(a, tmp_path / "a.md")
    assert quota.used_today() == 3              # 真上传了才记账，按整份页数


def test_segmented_pages_are_booked_once_per_range(tmp_path, monkeypatch):
    """分段转换每段只提交一段页码，账要按段累加：整份 288 页 = 200 + 88，
    既不能只记一段，也不能把整份记两遍。"""
    from app.engine import quota

    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    a = _real_pdf(tmp_path / "big.pdf", 288)
    for start, end, pages in ((1, 200, 200), (201, 288, 88)):
        s = FakeSession()
        s.zip_bodies = {f"https://z/{start}": _make_zip(tmp_path / f"z{start}", {"full.md": b"x"})}
        s.post_responses = [FakeResp(body={"code": 0, "data": {
            "batch_id": f"b{start}", "file_urls": [f"https://up/{start}"]}})]
        s.get_responses = [FakeResp(body={"data": {"extract_result": [
            {"state": "done", "data_id": "f1", "full_zip_url": f"https://z/{start}"}]}})]
        _client(s).convert(a, tmp_path / f"big.part{start}.md", page_ranges=f"{start}-{end}")
    assert quota.used_today() == 288


def test_signed_url_never_reaches_the_log(tmp_path, monkeypatch, caplog):
    """新增的日志行也必须过 redact：预签名地址是短期凭证，约定不能进日志。"""
    import logging

    import requests

    from app.core import app_log

    monkeypatch.setattr(client_mod, "_SLEEP", lambda _s: None)
    caplog.set_level(logging.INFO, logger=app_log.get().name)
    a = tmp_path / "a.pdf"; a.write_bytes(b"a")
    s = FakeSession()
    s.post_responses = [FakeResp(body={"code": 0, "data": {
        "batch_id": "b1", "file_urls": ["https://up/1"]}})]
    s.get_responses = [FakeResp(body={"data": {"extract_result": [
        {"state": "done", "data_id": "f1", "full_zip_url": "https://z/1"}]}})]

    def boom(url, **kw):
        s.gets.append(url)
        if url.startswith("https://z/"):
            raise requests.ConnectionError(
                "HTTPSConnectionPool: https://z/1?Signature=SECRETVALUE&token=TK")
        return s.get_responses.pop(0)

    s.get = boom
    results = _client(s).convert_batch([(a, tmp_path / "a.md")])
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRETVALUE" not in text and "TK" not in text
    assert "<REDACTED>" in text
    assert results[0][2]

