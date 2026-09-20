from app.engine.errors import MineruError, friendly_message, server_failure_message


def test_friendly_by_code():
    assert "Key 失效" in friendly_message(MineruError("x", code="A0202"))
    assert "Key 失效" in friendly_message(MineruError("x", code="401"))
    assert "200MB" in friendly_message(MineruError("x", code="-60005"))
    assert "额度" in friendly_message(MineruError("x", code="-60018"))
    assert "网络" in friendly_message(MineruError("x", code="NETWORK"))


def test_friendly_override_wins():
    exc = MineruError("raw", code="A0202", friendly="自定义")
    assert friendly_message(exc) == "自定义"


def test_unknown_code_falls_back_to_raw():
    exc = MineruError("原始错误")
    assert friendly_message(exc) == "原始错误"


def test_validation_error_friendly():
    msg = friendly_message(MineruError("x", code="-10002"))
    assert "文件名" in msg


def test_cancelled_friendly():
    msg = friendly_message(MineruError("x", code="CANCELLED"))
    assert "取消" in msg
    assert "额度" in msg


def test_transient_service_codes_friendly():
    """官方错误码表里“请稍后再试”那一类：文案要说明程序会自动重试。"""
    for code in ("-10001", "-60007", "-60009", "-60010"):
        msg = friendly_message(MineruError("x", code=code))
        assert "自动" in msg and "重试" in msg, code


def test_html_quota_code_friendly():
    assert "额度" in friendly_message(MineruError("x", code="-60019"))


def test_file_level_codes_friendly():
    assert "格式" in friendly_message(MineruError("x", code="-60002"))
    assert "损坏" in friendly_message(MineruError("x", code="-60003"))
    assert "空" in friendly_message(MineruError("x", code="-60004"))
    assert "重试" in friendly_message(MineruError("x", code="-60017"))
    assert "页数" in friendly_message(MineruError("x", code="-60021"))


def test_server_failure_message_translates_known_english():
    """实测服务端 task 级 failed 的 err_msg 是英文，必须翻成中文再给用户。"""
    msg = server_failure_message("parsing failed, please try again later")
    assert "parsing failed" not in msg
    assert ("稍后" in msg) or ("重试" in msg)
    assert "格式不支持" in server_failure_message("unsupported file type")


def test_server_failure_message_keeps_unknown_text():
    assert server_failure_message("something never seen") == "something never seen"


def test_server_failure_message_handles_empty():
    assert server_failure_message("") == ""
    assert server_failure_message(None) == ""
