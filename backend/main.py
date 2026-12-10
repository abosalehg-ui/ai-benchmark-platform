"""خادم FastAPI لمنصة البنشمارك."""
from __future__ import annotations

import asyncio
import csv
import io
import json as jsonlib
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from backend import db
from backend.benchmarks import (
    BENCHMARKS,
    filter_problems,
    get_benchmark_categories,
    get_benchmark_difficulties,
    list_benchmarks,
    make_benchmark,
)
from backend.drift import drift_series
from backend.logging_config import get_logger, setup_logging
from backend.netguard import UnsafeURLError, validate_base_url
from backend.pricing import PRICING, PRICING_LAST_VERIFIED, get_price
from backend.providers import PROVIDERS
from backend.providers._http import close_http_client
from backend.providers.base import estimate_tokens_from_text
from backend.providers.ollama import OllamaProvider
from backend.runner import (
    ModelTarget,
    RunRequest,
    event_to_sse,
    run_benchmark,
    unpriced_targets,
)
from backend.sandbox import backend_status
from backend.security import (
    SecurityHeadersMiddleware,
    api_token_configured,
    require_api_token,
    sanitize_csv_cell,
)

ROOT = Path(__file__).parent.parent
FRONTEND_DIR = ROOT / "frontend"

logger = get_logger(__name__)

# أسماء المزوّدين المسموحة — تُستخدم لبناء نوع Literal يفرضه Pydantic
ProviderName = Literal[tuple(PROVIDERS)]  # type: ignore[valid-type]


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    db.init_db()
    sandbox = backend_status()
    logger.info(
        "المنصّة جاهزة — sandbox=%s (%s)، مصادقة=%s",
        sandbox["backend"],
        "معزول" if sandbox["is_isolated"] else "بلا عزل",
        "مفعّلة" if api_token_configured() else "معطّلة (بلا API_TOKEN)",
    )
    if not sandbox["is_isolated"]:
        logger.warning("sandbox بلا عزل — %s", sandbox["note"])
    try:
        yield
    finally:
        # العميل المشترك يعيش بعمر العملية؛ إغلاقه هنا يمنع تسريب الاتصالات
        await close_http_client()
        db.close_all_connections()


app = FastAPI(title="AI Benchmark Platform", version="0.2.0", lifespan=lifespan)

app.add_middleware(SecurityHeadersMiddleware)

# المنصّة مصمّمة للاستخدام المحلي. لو احتجت توسيع origins حدّد ALLOWED_ORIGINS كـ env.
_default_origins = "http://localhost:8000,http://127.0.0.1:8000"
_allowed = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", _default_origins).split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-API-Token"],
)

# كل مسارات /api تمرّ عبر الفحص. بلا API_TOKEN في البيئة الـ dependency
# تمرّ فوراً، فالتشغيل المحلي يبقى بلا احتكاك.
protected = [Depends(require_api_token)]


# ================== نماذج الطلبات ==================

class TargetBody(BaseModel):
    """نموذج مستهدف. المزوّد مقيّد بقائمة معروفة والعنوان يمرّ بفحص SSRF."""
    provider: ProviderName
    model: str = Field(min_length=1, max_length=200)
    api_key: str = Field(default="", max_length=500)
    base_url: str | None = Field(default=None, max_length=500)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, v: str | None) -> str | None:
        """فحص لا يلمس الشبكة: مُتحقِّقات Pydantic تعمل داخل حلقة الأحداث.

        العناوين الحرفية (وهي كل ما يهمّ في SSRF النمطي) تُرفض هنا بـ422.
        الأسماء التي تحتاج DNS تُفحص في ``post_run`` عبر ``asyncio.to_thread``.
        """
        if not v:
            return None
        try:
            return validate_base_url(v, resolve=False)
        except UnsafeURLError as e:
            raise ValueError(str(e)) from e

    @model_validator(mode="after")
    def _base_url_only_for_ollama(self) -> TargetBody:
        """المزوّدون السحابيون يستخدمون عنوانهم الثابت ويتجاهلون ``base_url``.

        كان يُقبل ويُفحص بـ DNS ثم يُرمى بصمت، فيظن المستخدم أنه يختبر خادمه
        وهو يختبر الخدمة الرسمية.
        """
        if self.base_url and self.provider != "ollama":
            raise ValueError(
                f"base_url مدعوم لمزوّد ollama فقط — {self.provider} يستخدم عنوانه الرسمي."
            )
        return self


class JudgeBody(BaseModel):
    provider: ProviderName
    model: str = Field(min_length=1, max_length=200)
    api_key: str = Field(default="", max_length=500)


class RunRequestBody(BaseModel):
    benchmark: str
    n_problems: int = Field(default=10, ge=1, le=200)
    targets: list[TargetBody] = Field(min_length=1, max_length=10)
    judge: JudgeBody | None = None
    use_cache: bool = True
    budget_usd: float | None = Field(default=None, ge=0)
    categories: list[str] = Field(default_factory=list, max_length=50)
    difficulties: list[str] = Field(default_factory=list, max_length=20)
    enforce_safety: bool = True
    #: موافقة صريحة على تنفيذ كود النماذج بلا عزل حقيقي. التحذير وحده كان
    #: يُعرض **بعد** بدء التنفيذ، أي أنه يخبر المستخدم بما جرى لا بما سيجري.
    allow_unisolated: bool = False


class EstimateRequestBody(BaseModel):
    benchmark: str
    n_problems: int = Field(default=10, ge=1, le=200)
    targets: list[TargetBody] = Field(default_factory=list, max_length=10)
    categories: list[str] = Field(default_factory=list, max_length=50)
    difficulties: list[str] = Field(default_factory=list, max_length=20)
    avg_output_tokens: int = Field(default=200, ge=1, le=4000)


# ================== المسارات API ==================

@app.get("/api/providers", dependencies=protected)
def get_providers():
    """قائمة المزودين والنماذج المتاحة لكل واحد."""
    out = []
    for name, cls in PROVIDERS.items():
        out.append({
            "id": name,
            "models": cls.available_models,
            "needs_api_key": name != "ollama",
        })
    return {"providers": out}


@app.get("/api/benchmarks", dependencies=protected)
def get_benchmarks():
    return {"benchmarks": list_benchmarks()}


@app.get("/api/pricing", dependencies=protected)
def get_pricing():
    return {"pricing": PRICING, "last_verified": PRICING_LAST_VERIFIED}


@app.get("/api/config", dependencies=protected)
def get_config():
    """إعدادات يحتاجها العميل ليعرف حدود الخادم بدل تخمينها."""
    return {
        "max_problems": 200,
        "max_targets": 10,
        "auth_required": api_token_configured(),
    }


@app.get("/api/ollama/models", dependencies=protected)
async def get_ollama_models(base_url: str = "http://localhost:11434"):
    """جلب النماذج المثبتة محلياً في Ollama.

    يرجع: {"models": [...], "error": str | null}
    """
    try:
        # في thread: ``getaddrinfo`` متزامن وقد يحجب ثوانٍ عند DNS بطيء،
        # وهذا المسار يُستدعى تلقائياً عند فتح الصفحة
        safe_url = await asyncio.to_thread(validate_base_url, base_url)
    except UnsafeURLError as e:
        raise HTTPException(400, f"عنوان Ollama مرفوض: {e}") from e
    p = OllamaProvider(base_url=safe_url)
    return await p.list_local_models()


@app.get("/api/benchmarks/{benchmark_id}/categories", dependencies=protected)
def get_categories(benchmark_id: str):
    """قائمة التصنيفات المتاحة في البنشمارك (لو الداتاست يدعمها)."""
    if benchmark_id not in BENCHMARKS:
        raise HTTPException(404, "بنشمارك غير معروف")
    return {"categories": get_benchmark_categories(benchmark_id)}


@app.get("/api/benchmarks/{benchmark_id}/difficulties", dependencies=protected)
def get_difficulties(benchmark_id: str):
    """قائمة مستويات الصعوبة المتاحة في البنشمارك."""
    if benchmark_id not in BENCHMARKS:
        raise HTTPException(404, "بنشمارك غير معروف")
    return {"difficulties": get_benchmark_difficulties(benchmark_id)}


@app.post("/api/estimate", dependencies=protected)
def estimate_cost(req: EstimateRequestBody):
    """تقدير تكلفة التشغيل قبل الانطلاق.

    يحسب متوسط طول الـ prompt من الداتاست الفعلي، ثم يضرب في أسعار كل نموذج.
    """
    if req.benchmark not in BENCHMARKS:
        raise HTTPException(404, "بنشمارك غير معروف")

    benchmark = make_benchmark(req.benchmark)
    problems = filter_problems(benchmark.load(), req.categories, req.difficulties)
    problems = problems[: req.n_problems]
    if not problems:
        return {"total_usd": 0.0, "per_target": [], "n_problems_effective": 0, "notes": "لا توجد مسائل بعد الفلترة"}

    sys_tokens = estimate_tokens_from_text(benchmark.system_prompt or "")
    prompt_tokens = [
        estimate_tokens_from_text(benchmark.build_prompt(p)) + sys_tokens
        for p in problems
    ]
    total_input_tokens = sum(prompt_tokens)
    total_output_tokens = req.avg_output_tokens * len(problems)

    per_target = []
    grand_total = 0.0
    for t in req.targets:
        price = get_price(t.provider, t.model)
        cost = 0.0
        if price:
            cost = (
                (total_input_tokens / 1_000_000) * price["input"]
                + (total_output_tokens / 1_000_000) * price["output"]
            )
        per_target.append({
            "provider": t.provider,
            "model": t.model,
            "estimated_input_tokens": total_input_tokens,
            "estimated_output_tokens": total_output_tokens,
            "estimated_cost_usd": round(cost, 6),
            "has_price": price is not None,
        })
        grand_total += cost

    # نسمّي النماذج بلا سعر بدل عدّها فقط: هي نفسها التي يعجز حدّ الميزانية
    # عن رؤيتها أثناء التشغيل، فالمستخدم يستحق معرفة أيّها قبل أن يضع حدّاً
    unpriced = unpriced_targets([
        ModelTarget(provider=t.provider, model=t.model, api_key="") for t in req.targets
    ])

    return {
        "total_usd": round(grand_total, 6),
        "per_target": per_target,
        "n_problems_effective": len(problems),
        "unpriced_models": unpriced,
        "notes": "تقدير تقريبي مبنياً على طول النص (~3 حرف/توكن). التكلفة الفعلية قد تختلف.",
    }


@app.post("/api/run", dependencies=protected)
async def post_run(req: RunRequestBody, request: Request):
    """تشغيل بنشمارك مع streaming لحظي عبر SSE."""
    if req.benchmark not in BENCHMARKS:
        raise HTTPException(404, f"بنشمارك غير معروف: {req.benchmark}")

    # التحقّق كان في الواجهة فقط: طلب مباشر بلا حَكَم كان يُقبَل بـ200، ويُنفق
    # تكلفة كل الاستدعاءات، ثم تفشل كل مسألة ويُحفظ الـ run بحالة "completed"
    if BENCHMARKS[req.benchmark].needs_judge and req.judge is None:
        raise HTTPException(
            400,
            f"بنشمارك «{req.benchmark}» يحتاج نموذج حَكَم — حدّد judge في الطلب.",
        )

    # الفحص الكامل لعناوين المضيفين (يحلّ DNS) خارج حلقة الأحداث. المُتحقِّق
    # في ``TargetBody`` فحص الشكل والعناوين الحرفية بلا لمس الشبكة.
    for t in req.targets:
        if t.base_url:
            try:
                await asyncio.to_thread(validate_base_url, t.base_url)
            except UnsafeURLError as e:
                raise HTTPException(400, f"عنوان مرفوض لـ{t.provider}/{t.model}: {e}") from e

    # تنفيذ كود يُنتجه نموذج خارجي على جهاز المستخدم بلا عزل يحتاج قراراً
    # واعياً. القائمة السوداء في مسار subprocess مُثبَت تجاوزها في
    # ``tests/test_sandbox.py::test_blacklist_is_known_to_be_bypassable``.
    sandbox_backend: str | None = None
    if BENCHMARKS[req.benchmark].executes_code:
        sandbox = await asyncio.to_thread(backend_status)
        if not sandbox["is_isolated"] and not req.allow_unisolated:
            raise HTTPException(
                400,
                "هذا البنشمارك ينفّذ كوداً يكتبه النموذج، والـ sandbox الحالي "
                f"({sandbox['backend']}) بلا عزل حقيقي: القائمة السوداء لا تمنع "
                "قراءة الملفات ولا الشبكة الصادرة. ثبّت Docker (أو اضبط "
                "SANDBOX_BACKEND=docker)، أو أكّد الموافقة عبر allow_unisolated.",
            )
        # الـ backend الذي وافق عليه المستخدم يُثبَّت للتشغيل كله. كان يُعاد
        # اختياره لكل مسألة، فتعطّلُ Docker في المنتصف يحوّل البقيّة بصمت إلى
        # subprocess بلا عزل ولا موافقة.
        sandbox_backend = sandbox["backend"]

    targets = [
        ModelTarget(
            provider=t.provider,
            model=t.model,
            api_key=t.api_key,
            base_url=t.base_url,
        )
        for t in req.targets
    ]

    judge = None
    if req.judge:
        judge = ModelTarget(
            provider=req.judge.provider,
            model=req.judge.model,
            api_key=req.judge.api_key,
        )

    run_req = RunRequest(
        benchmark=req.benchmark,
        targets=targets,
        n_problems=req.n_problems,
        judge=judge,
        use_cache=req.use_cache,
        budget_usd=req.budget_usd,
        categories=req.categories,
        difficulties=req.difficulties,
        enforce_safety=req.enforce_safety,
        sandbox_backend=sandbox_backend,
    )

    async def stream():
        async for ev in run_benchmark(run_req, is_disconnected=request.is_disconnected):
            yield event_to_sse(ev)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/runs", dependencies=protected)
def get_runs():
    return {"runs": db.list_runs()}


@app.get("/api/runs/{run_id}", dependencies=protected)
def get_run(run_id: str, include_details: bool = False):
    """ملخّص الـ run.

    ``details`` **لا تُعاد افتراضياً**: تشغيل بالحدّ الأقصى (200 مسألة × 10
    نماذج) يعطي 2000 صفّاً بردود حتى 5000 حرف — استجابة تتجاوز 10 ميغابايت
    كانت تُطلب ثلاث مرّات لنفس الـ run. استخدم ``/details`` المقسّم بدلاً منها،
    أو ``include_details=true`` لسلوك التوافق القديم.
    """
    run = db.get_run(run_id, include_details=include_details)
    if not run:
        raise HTTPException(404, "Run غير موجود")
    return run


@app.get("/api/runs/{run_id}/details", dependencies=protected)
def get_run_details(
    run_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    provider: str | None = None,
    model: str | None = None,
):
    """تفاصيل نتائج الـ run مقسّمة على صفحات، مع فلترة اختيارية بالنموذج."""
    if not db.run_exists(run_id):
        raise HTTPException(404, "Run غير موجود")
    return db.get_run_details(
        run_id, limit=limit, offset=offset, provider=provider, model=model
    )


@app.get("/api/drift", dependencies=protected)
def get_drift(
    benchmark: str,
    include_partial: bool = False,
    max_runs: int = Query(default=50, ge=2, le=200),
):
    """تتبّع انحراف النماذج عبر الزمن على بنشمارك واحد.

    يربط تشغيلات نفس (بنشمارك، نموذج) ليُظهر الاتجاه بدل أن يبقى كل تشغيل
    جزيرة في السجل. النقاط تحمل بصمة نطاقها حتى لا يُقارَن تشغيل 10 مسائل
    بتشغيل 200 ويُسمّى الفرق انحرافاً.
    """
    if benchmark not in BENCHMARKS:
        raise HTTPException(404, f"بنشمارك غير معروف: {benchmark}")
    return drift_series(
        benchmark, include_partial=include_partial, max_runs=max_runs
    )


@app.get("/api/runs/{run_id}/h2h", dependencies=protected)
def get_run_h2h(run_id: str):
    """مصفوفة المقارنة الزوجية (Head-to-Head) للـ run."""
    h2h = db.head_to_head(run_id)
    if h2h is None:
        raise HTTPException(404, "Run غير موجود")
    return h2h


@app.get("/api/runs/{run_id}/export", dependencies=protected)
def export_run(run_id: str, format: str = "json"):
    """تصدير نتائج Run كاملة بصيغة JSON أو CSV."""
    # ``run_id`` يدخل في ترويسة ``Content-Disposition``. هو اليوم 8 محارف hex
    # من ``uuid4`` فالحقن غير ممكن، لكن الدفاع لا يُبنى على افتراض عن مصدر
    # المعرّف: نثبّت الشكل هنا بدل الاعتماد على أنه لن يتغيّر
    if not re.fullmatch(r"[0-9a-f]{1,32}", run_id):
        raise HTTPException(404, "Run غير موجود")
    # التصدير هو المكان الوحيد الذي يحتاج كل التفاصيل دفعةً واحدة
    run = db.get_run(run_id, include_details=True)
    if not run:
        raise HTTPException(404, "Run غير موجود")

    fmt = format.lower()
    if fmt == "json":
        body = jsonlib.dumps(run, ensure_ascii=False, indent=2)
        return PlainTextResponse(
            body,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="run_{run_id}.json"'},
        )
    if fmt == "csv":
        buf = io.StringIO()
        cols = [
            "run_id", "provider", "model", "problem_id", "correct", "raw_score",
            "latency_ms", "input_tokens", "output_tokens", "cost_usd",
            "judgment", "error", "response_text",
        ]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for d in run.get("details", []):
            # sanitize: ردود النماذج قد تبدأ بـ = أو + فيفسّرها Excel كصيغة
            w.writerow({k: sanitize_csv_cell(d.get(k, "")) for k in cols})
        # BOM علشان Excel يفتح UTF-8 صح
        return PlainTextResponse(
            "﻿" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="run_{run_id}.csv"'},
        )
    raise HTTPException(400, "format يجب أن يكون json أو csv")


@app.delete("/api/runs/{run_id}", dependencies=protected)
def delete_run(run_id: str):
    if not db.delete_run(run_id):
        raise HTTPException(404, "Run غير موجود")
    logger.info("حُذف run %s", run_id)
    return {"ok": True}


@app.get("/api/sandbox/status", dependencies=protected)
def get_sandbox_status():
    """معلومات عن sandbox backend الحالي (docker / subprocess)."""
    return backend_status()


@app.get("/api/cache/stats", dependencies=protected)
def get_cache_stats():
    return db.cache_stats()


@app.delete("/api/cache", dependencies=protected)
def clear_cache():
    n = db.cache_clear()
    logger.info("فُرِّغ الـ cache — %d مدخل", n)
    return {"cleared": n}


# ================== الواجهة ==================

if FRONTEND_DIR.exists():
    @app.get("/")
    def index():
        return FileResponse(FRONTEND_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
