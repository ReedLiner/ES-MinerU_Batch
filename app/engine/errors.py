"""错误类型与面向用户的大白话文案。"""

from __future__ import annotations

import re

KEY_INVALID = "Key 失效了，请去 https://mineru.net/apiManage 重新生成，然后在设置里更换。"

_RESUME_HINT = "已保留进度，重试会跳过已完成的分段。"

# 预签名 URL 的签名参数（短期凭证），一律脱敏后再进入错误消息/日志
_REDACT_RE = re.compile(
    r"(?i)([?&](?:expires|signature|key-pair-Id|token|sig|x-amz-signature|x-amz-credential)=)[^&\s]+"
)


def redact(text: str) -> str:
    """剥掉 URL 中的签名/令牌参数，防止临时凭证泄入日志与界面。"""
    return _REDACT_RE.sub(r"\1<REDACTED>", text or "")


class MineruError(RuntimeError):
    def __init__(self, message: str, code: str | None = None, friendly: str | None = None):
        super().__init__(message)
        self.code = code
        self.friendly = friendly
        self.retry_after: float | None = None  # 429 时取自 Retry-After 头（秒）


_FRIENDLY_BY_CODE = {
    "A0202": KEY_INVALID,
    "A0211": KEY_INVALID,
    "401": KEY_INVALID,
    "403": KEY_INVALID,
    "-500": "MinerU 认为这次请求的参数不对，请重试；若反复出现请在设置里换个 Key。",
    "-10001": "MinerU 服务暂时异常，程序会自动稍等后重试，请稍候。",
    "-10002": "MinerU 拒绝了这次请求（通常是文件名过长或含特殊字符），请改短文件名后重试。",
    "-60001": "申请上传链接失败，程序会自动稍等后重试。",
    "-60002": "文件格式不支持：MinerU 只接受 PDF、图片（png/jpg/jpeg/webp/gif/bmp）、Doc/Docx、PPT/PPTx、Xls/Xlsx 和 HTML。",
    "-60003": "MinerU 读不出这个文件，可能已损坏，请确认能正常打开后重试。",
    "-60004": "这是个空文件（0 字节），MinerU 无法处理。",
    "-60005": "这个文件超过 200MB，在线版处理不了，请拆分或压缩后再试。",
    "-60006": "页数超过单次上限，请重试（程序会自动分段处理）。",
    "-60007": "MinerU 解析服务暂时不可用，程序会自动稍等后重试，请稍候。",
    "-60008": "MinerU 读取文件超时，请稍后重试。",
    "-60009": "MinerU 提交队列已满，程序会自动稍等后重试，请稍候。",
    "-60010": "MinerU 这次没解析成功，程序会自动稍等后重试，请稍候。",
    "-60011": "MinerU 没拿到已上传的文件，请重试。",
    "-60012": "任务找不到了（可能被删除），请重新转换这个文件。",
    "-60013": "这个任务不属于当前 Key，无法查看结果。",
    "-60014": "正在运行的任务暂时停不掉，程序会继续等待结果。",
    "-60015": "MinerU 转换该文件格式失败，可以先转成 PDF 再试。",
    "-60016": "MinerU 导出目标格式失败，请稍后重试或换一种输出格式。",
    "-60017": "MinerU 内部重试次数已用尽，这个文件今天大概率转不出来，请稍后再试。",
    "-60018": "今天的转换额度用完了，明天再试或升级套餐。",
    "-60019": "今天解析 HTML 文件的额度用完了，明天再试。",
    "-60020": "MinerU 拆分文件失败，请稍后重试。",
    "-60021": "MinerU 读不出这个 PDF 的页数，文件可能损坏，请检查后重试。",
    "-60022": "MinerU 没能读到文件内容（可能是网络或限频），请稍后重试。",
    "NETWORK": f"网络异常，请检查网络后重试。{_RESUME_HINT}",
    "TIMEOUT": f"转换超时了，请稍后重试。{_RESUME_HINT}",
    "RATE_LIMIT": "请求太频繁（触发限流），程序会自动稍等后重试，请稍候。",
    "HTTP_5XX": "MinerU 服务暂时不可用，程序会自动稍等后重试。",
    "BAD_RESPONSE": "MinerU 返回了无法识别的内容，程序会自动稍等后重试。",
    "LOCAL_ERROR": "本地文件读取失败（可能无权限或被其他程序占用），请检查后重试。",
    "CANCELLED": (
        "已取消该任务。已提交给 MinerU 的部分服务端可能仍会完成转换并消耗额度；"
        "已完成的分段文件已保留，重试可续跑。"
    ),
}

# 任务级 err_msg 实测是英文，只翻译亲眼见过的两种，其余保留原文（猜错比不猜更糟）
_SERVER_MESSAGES = (
    ("unsupported file type", "文件格式不支持，MinerU 无法解析这个文件（换一个常见格式或转成 PDF 再试）"),
    ("parsing failed", "MinerU 解析失败，请稍后重试"),
)


def server_failure_message(msg: str | None) -> str:
    """翻译服务端返回的失败原因；认不出的原文保留，便于排障。"""
    text = (msg or "").strip()
    if not text:
        return ""
    low = text.lower()
    for needle, friendly in _SERVER_MESSAGES:
        if needle in low:
            return friendly
    return text


def friendly_message(exc: MineruError) -> str:
    if exc.friendly:
        return exc.friendly
    if exc.code and exc.code in _FRIENDLY_BY_CODE:
        return _FRIENDLY_BY_CODE[exc.code]
    return str(exc)
