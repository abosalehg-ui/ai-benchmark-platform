"""Sandbox مبني على Docker — عزل قوي وآمن.

كل تشغيل في container مؤقت:
- بدون شبكة (--network=none)
- محدود الذاكرة والـ CPU
- نظام ملفات للقراءة فقط (--read-only)
- مستخدم غير root
- pids limit
- يُحذَف تلقائياً بعد الانتهاء (--rm)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from backend.sandbox.base import SandboxResult, run_bounded

DEFAULT_IMAGE = os.getenv("SANDBOX_DOCKER_IMAGE", "python:3.11-slim")
DEFAULT_MEMORY = os.getenv("SANDBOX_DOCKER_MEMORY", "256m")
DEFAULT_CPUS = os.getenv("SANDBOX_DOCKER_CPUS", "0.5")
DEFAULT_PIDS = os.getenv("SANDBOX_DOCKER_PIDS", "64")


#: مهلة صلاحية نتيجة الفحص. الفحص يشغّل عملية ``docker version`` كاملة
#: (100–300ms على جهاز فيه Docker Desktop)، وكان يُستدعى من ``_choose_backend``
#: **لكل مسألة** HumanEval ومرّتين في ``backend_status`` — أي 50 عملية قبل بدء
#: تشغيل من 10 مسائل × 5 نماذج. الحالة تخصّ الجهاز لا الاستدعاء.
_AVAILABILITY_TTL_SECONDS = 60.0
_availability_cache: tuple[float, bool] | None = None


def _probe_docker() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        r = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, timeout=5,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def reset_availability_cache() -> None:
    """يُبطل الـ cache — تستخدمه الاختبارات، ويصلح بعد تثبيت Docker أثناء التشغيل."""
    global _availability_cache
    _availability_cache = None


def is_available() -> bool:
    """هل Docker متاح وقابل للاستخدام؟ النتيجة محفوظة لمدّة دقيقة."""
    global _availability_cache
    now = time.monotonic()
    if _availability_cache is not None:
        checked_at, value = _availability_cache
        if now - checked_at < _AVAILABILITY_TTL_SECONDS:
            return value
    value = _probe_docker()
    _availability_cache = (now, value)
    return value


#: مهلة سحب الصورة. منفصلة عن مهلة المسائل: السحب الأول كان يجري داخل مهلة
#: 15 ثانية لأوّل مسألة فتنتهي بالمهلة وتُحسب إجابة خاطئة للنموذج.
_PULL_TIMEOUT_SECONDS = int(os.getenv("SANDBOX_DOCKER_PULL_TIMEOUT", "600"))
_MISSING_DOCKER = "Docker غير مثبّت — استخدم SANDBOX_BACKEND=subprocess"

_ready_images: set[str] = set()
_image_lock = threading.Lock()


def reset_image_cache() -> None:
    """يُبطل معرفة الصور الجاهزة — للاختبارات."""
    with _image_lock:
        _ready_images.clear()


def ensure_image(image: str = DEFAULT_IMAGE) -> str | None:
    """يتأكّد أن الصورة موجودة محلياً ويسحبها مرّة واحدة إن لم تكن.

    يرجع ``None`` عند النجاح أو رسالة الخطأ. القفل يمنع عدّة مسائل متزامنة
    من سحب الصورة نفسها في وقت واحد.
    """
    with _image_lock:
        if image in _ready_images:
            return None
        try:
            inspect = subprocess.run(
                ["docker", "image", "inspect", image],
                capture_output=True, text=True, timeout=30,
            )
            if inspect.returncode != 0:
                pull = subprocess.run(
                    ["docker", "pull", image],
                    capture_output=True, text=True, timeout=_PULL_TIMEOUT_SECONDS,
                )
                if pull.returncode != 0:
                    detail = (pull.stderr or pull.stdout or "").strip()[:200]
                    return f"تعذّر سحب صورة Docker «{image}»: {detail}"
        except FileNotFoundError:
            return _MISSING_DOCKER
        except subprocess.TimeoutExpired:
            return f"انتهت مهلة تجهيز صورة Docker «{image}»"
        except OSError as e:
            return f"تعذّر تجهيز صورة Docker «{image}»: {e}"
        _ready_images.add(image)
        return None


_DAEMON_ERROR_MARKERS = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "error response from daemon",
    "is the docker daemon running",
)


def _is_daemon_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(m in low for m in _DAEMON_ERROR_MARKERS)


def _infra_failure(message: str, *, timed_out: bool = False) -> SandboxResult:
    return SandboxResult(
        passed=False, error=message, infra_error=message,
        timed_out=timed_out, backend="docker",
    )


def run(
    code: str,
    test_code: str = "",
    timeout: int = 5,
    enforce_safety: bool = True,  # noqa: ARG001 -- Docker معزول، فحص الكود غير ضروري
) -> SandboxResult:
    full_code = f"{code}\n\n{test_code}"

    image_error = ensure_image(DEFAULT_IMAGE)
    if image_error:
        return _infra_failure(image_error)

    with tempfile.TemporaryDirectory() as tmpdir:
        script_path = os.path.join(tmpdir, "solution.py")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(full_code)
        # الحاوية تعمل بمستخدم nobody (65534)، و``TemporaryDirectory`` يُنشئ
        # المجلّد بصلاحية 0700 لمالكه على المضيف. الملف وحده بـ0644 لا يكفي:
        # بلا صلاحية العبور (x) على المجلّد يفشل التشغيل بـ
        # «can't open file '/sandbox/solution.py': Permission denied» —
        # أي أن تحصين ``--user`` كان يكسر الـ sandbox بصمت بدل أن يؤمّنه.
        # المحتوى كود مولَّد من نموذج بلا أسرار، والمجلّد مؤقّت ويُحذف فوراً.
        os.chmod(tmpdir, 0o755)
        os.chmod(script_path, 0o644)

        name = f"benchsbx-{uuid.uuid4().hex[:10]}"
        cmd = [
            "docker", "run",
            "--name", name,
            "--rm",
            # الصورة جُهّزت في ``ensure_image``؛ أي سحب هنا كان سيجري داخل
            # مهلة المسألة
            "--pull=never",
            "--network=none",
            f"--memory={DEFAULT_MEMORY}",
            f"--cpus={DEFAULT_CPUS}",
            f"--pids-limit={DEFAULT_PIDS}",
            "--read-only",
            # noexec: يُبطل تنفيذ ملفات يكتبها الكود في /tmp، وهو ما كان
            # يُضعف فائدة --read-only. الكود نفسه يُنفَّذ من /sandbox المركّب ro
            "--tmpfs=/tmp:size=64m,noexec,nosuid,nodev",
            "--security-opt=no-new-privileges",
            "--cap-drop=ALL",  # الحاوية لا تحتاج أي قدرة نواة
            "--user=65534:65534",  # nobody:nogroup
            "-v", f"{tmpdir}:/sandbox:ro",
            "-w", "/sandbox",
            DEFAULT_IMAGE,
            "python", "solution.py",
        ]

        # نمنح Docker مهلة إضافية (5s) فوق timeout الكود للسماح بـ startup
        wall_timeout = timeout + 5

        try:
            result = run_bounded(cmd, timeout=wall_timeout)
        except subprocess.TimeoutExpired:
            # نقتل الـ container إذا لم يخرج
            subprocess.run(
                ["docker", "kill", name],
                capture_output=True, timeout=5,
            )
            # المهلة هنا تشمل إقلاع الحاوية، فلا نعرف إن كان الكود هو البطيء
            # أم الجهاز المزدحم — نسجّلها مع ذلك كمهلة كود (السلوك المتوقّع
            # لحلقة لا تنتهي)، والـ semaphore في ``run_python_code`` يحدّ الزحام.
            return SandboxResult(
                passed=False,
                timed_out=True,
                error=f"انتهى الوقت المسموح ({timeout}s)",
                backend="docker",
            )
        except FileNotFoundError:
            return _infra_failure(_MISSING_DOCKER)
        except Exception as e:
            return _infra_failure(f"{type(e).__name__}: {e}")

        # 125: خطأ من Docker نفسه (صورة مفقودة، خيار مرفوض) لا من الكود.
        # 126/127: تعذّر تشغيل python داخل الصورة. والـ daemon المتوقّف يخرج
        # بـ1 في إصدارات CLI الحديثة، فنتعرّفه من رسالته.
        if result.returncode in (125, 126, 127) or _is_daemon_error(result.stderr):
            detail = result.stderr.strip()[:300]
            return _infra_failure(f"فشل Docker (exit {result.returncode}): {detail}")
        return SandboxResult(
            passed=result.returncode == 0,
            stdout=result.stdout,
            stderr=result.stderr,
            error=None if result.returncode == 0 else f"Exit code {result.returncode}",
            backend="docker",
        )
