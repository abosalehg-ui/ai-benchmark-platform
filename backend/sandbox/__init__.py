"""واجهة موحّدة لكل sandbox backends.

اختيار الـ backend عبر SANDBOX_BACKEND env:
- "auto" (افتراضي): Docker إن وُجد، وإلا subprocess
- "docker": آمن، يحتاج Docker مثبّتاً
- "subprocess": سريع، يعتمد على blacklist — بلا عزل حقيقي

**لماذا الافتراضي "auto" لا "subprocess":** الكود المُنفَّذ هنا يأتي من نموذج
لغوي خارجي، والقائمة السوداء في ``base.py`` لا يمكن أن تنجح مبدئياً — بايثون
يمنح عشرات الطرق للوصول لأي شيء (``importlib``، ``getattr`` على البنى المدمجة،
وحدات شبكة غير مذكورة مثل ``ftplib``). وهي أصلاً لا تحظر ``open()`` فقراءة
``~/.ssh`` أو ``~/.aws/credentials`` تمرّ منها. ``auto`` يمنح العزل الحقيقي لمن
لديه Docker بلا أن يكسر شيئاً على من ليس لديه.

API عام:
- run_python_code(code, test_code, timeout, enforce_safety) -> SandboxResult
- extract_python_code(text) -> str
- current_backend_name() -> str
"""
from __future__ import annotations

import os
import threading

from backend.sandbox import docker_runner, subprocess_runner
from backend.sandbox.base import (
    DANGEROUS_IMPORTS,
    SandboxResult,
    extract_python_code,
    is_code_safe,
)


def _choose_backend() -> str:
    pref = os.getenv("SANDBOX_BACKEND", "auto").lower()
    if pref == "docker":
        return "docker"
    if pref == "subprocess":
        return "subprocess"
    # "auto" وأي قيمة غير معروفة: نفضّل العزل الحقيقي متى توفّر
    return "docker" if docker_runner.is_available() else "subprocess"


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


#: كم حاوية تعمل في وقت واحد. بلا حدّ كان تشغيل 10 نماذج × تزامن 5 يُطلق 50
#: حاوية معاً على جهاز المستخدم، فتنتهي مسائل صحيحة بالمهلة لأن الجهاز مزدحم.
#: يُقرأ عند الاستيراد؛ ``set_max_parallel`` للاختبارات.
_docker_slots = threading.BoundedSemaphore(_env_int("SANDBOX_MAX_PARALLEL", os.cpu_count() or 4))


def set_max_parallel(n: int) -> None:
    global _docker_slots
    _docker_slots = threading.BoundedSemaphore(max(1, n))


def resolve_backend() -> str:
    """الـ backend الذي يجب أن يُثبَّت لتشغيل كامل.

    يُستدعى **مرّة واحدة** في بداية التشغيل ويُمرَّر لكل مسألة. كان الاختيار
    يُعاد لكل مسألة، ففشلُ فحص Docker في منتصف التشغيل (ضغط، أو توقّف Docker
    Desktop) يحوّل بقيّة المسائل بصمت إلى subprocess بلا عزل — رغم أن
    المستخدم لم يوافق على ذلك.
    """
    return _choose_backend()


def current_backend_name() -> str:
    """ارجع اسم backend الذي سيُستخدم في الاستدعاء التالي."""
    return _choose_backend()


#: نصّ صريح عن حدود مسار subprocess. الصيغة القديمة («مناسب للاستخدام المحلي
#: فقط») كانت تُقلّل من الخطر: «محلي» هو بالضبط المكان الذي فيه مفاتيح المستخدم
#: ومستودعاته، والقائمة السوداء لا تحمي منه.
UNISOLATED_NOTE = (
    "subprocess بلا عزل حقيقي: القائمة السوداء لا تمنع قراءة الملفات "
    "(‎~/.ssh‎، ‎~/.aws‎) ولا الشبكة الصادرة. كود النماذج سيُنفَّذ على جهازك."
)
ISOLATED_NOTE = "Docker معزول — بلا شبكة، نظام ملفات للقراءة فقط، ومستخدم غير جذر."


def backend_status() -> dict:
    """معلومات عن backend المستخدم — لعرضها في الواجهة.

    ``is_available`` كان يُستدعى مرّتين هنا (مرّة داخل ``_choose_backend``
    ومرّة للحقل) — نفس السؤال يُسأل مرّتين في نفس الاستجابة.
    """
    docker_available = docker_runner.is_available()
    chosen = _choose_backend()
    return {
        "backend": chosen,
        "docker_available": docker_available,
        "is_isolated": chosen == "docker",
        "note": ISOLATED_NOTE if chosen == "docker" else UNISOLATED_NOTE,
    }


def run_python_code(
    code: str,
    test_code: str = "",
    timeout: int = 5,
    enforce_safety: bool = True,
    backend: str | None = None,
) -> SandboxResult:
    """تشغيل كود بايثون داخل الـ sandbox.

    ``backend``: الـ backend المثبَّت للتشغيل (من ``resolve_backend``). يُستخدم
    حرفياً بلا رجوع: لو كان ``docker`` وتعطّل Docker تعود النتيجة بـ
    ``infra_error`` بدل أن يُنفَّذ الكود بلا عزل. ``None`` يختار الآن (للاستدعاء
    المنفرد خارج تشغيل كامل).
    """
    chosen = backend or _choose_backend()
    if chosen == "docker":
        with _docker_slots:
            return docker_runner.run(code, test_code, timeout, enforce_safety)
    if chosen == "subprocess":
        return subprocess_runner.run(code, test_code, timeout, enforce_safety)
    raise ValueError(f"sandbox backend غير معروف: {chosen}")


__all__ = [
    "DANGEROUS_IMPORTS",
    "ISOLATED_NOTE",
    "UNISOLATED_NOTE",
    "SandboxResult",
    "backend_status",
    "current_backend_name",
    "extract_python_code",
    "is_code_safe",
    "resolve_backend",
    "run_python_code",
    "set_max_parallel",
]
