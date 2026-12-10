"""أنواع وأدوات مشتركة بين كل sandbox backends."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
from dataclasses import dataclass

#: حدّ ما نحتفظ به من كل مجرى (stdout/stderr) بالبايت. نخزّن 2000 حرف فقط،
#: والحرف في UTF-8 حتى 4 بايت.
OUTPUT_LIMIT_BYTES = 8000
OUTPUT_LIMIT_CHARS = 2000


# قائمة سوداء للاستيرادات الخطرة (تُستخدم في subprocess backend فقط؛
# Docker backend معزول فلا يحتاجها)
DANGEROUS_IMPORTS = [
    r"\bos\.system\b",
    r"\bos\.popen\b",
    r"\bos\.exec",
    r"\bos\.fork\b",
    r"\bos\.remove\b",
    r"\bos\.rmdir\b",
    r"\bos\.unlink\b",
    r"\bshutil\.rmtree\b",
    r"\bsubprocess\b",
    r"\b__import__\b",
    r"\beval\b",
    r"\bexec\b",
    r"\bcompile\b",
    r"\bsocket\b",
    r"\burllib\b",
    r"\brequests\b",
    r"\bhttpx\b",
]


@dataclass
class SandboxResult:
    """نتيجة تشغيل الكود."""
    passed: bool
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    timed_out: bool = False
    blocked_reason: str | None = None
    backend: str = ""  # "subprocess" أو "docker"
    #: عطل في البنية التحتية لا في كود النموذج (Docker متوقّف، تعذّر سحب
    #: الصورة، انتهاء مهلة الحاوية). يُسجَّل خطأَ تشغيل لا إجابةً خاطئة.
    infra_error: str | None = None


@dataclass
class BoundedOutput:
    returncode: int
    stdout: str
    stderr: str


def _drain(stream, buf: bytearray, limit: int) -> None:
    """يقرأ المجرى حتى نهايته ويحتفظ بأوّل ``limit`` بايت فقط.

    نواصل القراءة بعد الحدّ (ونرمي الباقي) حتى لا تمتلئ الأنبوبة فتتجمّد
    العملية الابن عند الكتابة.
    """
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            room = limit - len(buf)
            if room > 0:
                buf.extend(chunk[:room])
    finally:
        stream.close()


def _decode(buf: bytearray) -> str:
    return bytes(buf).decode("utf-8", errors="replace")[:OUTPUT_LIMIT_CHARS]


def run_bounded(
    cmd: list[str],
    *,
    timeout: float,
    limit: int = OUTPUT_LIMIT_BYTES,
    **popen_kwargs,
) -> BoundedOutput:
    """يشغّل أمراً بذاكرة مخرجات محدودة. يرفع ``subprocess.TimeoutExpired``.

    ``subprocess.run(capture_output=True)`` يجمع المخرجات **كاملة** ثم نقصّها:
    كود يطبع بلا توقّف لعشر ثوانٍ قد يجمع مئات الميغابايت، مضروبةً في عدد
    المسائل المتزامنة. هنا خيطان يفرّغان الأنبوبتين ويحتفظان بالبداية فقط.
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs)
    out, err = bytearray(), bytearray()
    threads = [
        threading.Thread(target=_drain, args=(proc.stdout, out, limit), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err, limit), daemon=True),
    ]
    for t in threads:
        t.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc, popen_kwargs.get("start_new_session", False))
        for t in threads:
            t.join(timeout=5)
        raise
    for t in threads:
        t.join(timeout=5)
    return BoundedOutput(proc.returncode, _decode(out), _decode(err))


def _kill(proc: subprocess.Popen, own_group: bool) -> None:
    """يقتل العملية — والمجموعة كاملة إن كانت في جلسة خاصة بها.

    ``subprocess.run`` عند المهلة يقتل الابن وحده؛ أحفاد يُمسكون الأنبوبة
    كانوا يُبقون القراءة معلّقة.
    """
    try:
        if own_group and hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def is_code_safe(code: str) -> tuple[bool, str | None]:
    """فحص أولي: هل الكود يحتوي على عمليات خطرة؟"""
    for pattern in DANGEROUS_IMPORTS:
        if re.search(pattern, code):
            return False, f"الكود يحتوي على عملية خطرة: {pattern}"
    return True, None


def extract_python_code(text: str) -> str:
    """استخراج كود بايثون من رد النموذج (يبحث عن code blocks)."""
    pattern = r"```(?:python|py)?\s*\n(.*?)```"
    matches = re.findall(pattern, text, re.DOTALL)
    if matches:
        return max(matches, key=len).strip()
    return text.strip()
