"""Agent 路由：每个任务独立端点，处理各自的输入格式。

端点列表（与旧版一一对应）：
  POST /api/agent/code_analysis              文件上传 → 代码分析
  POST /api/agent/service_packaging          文件上传 → 服务封装（含 ZIP 回传 + 会话记忆）
  POST /api/agent/mcp_test                   表单 → MCP 测试
  POST /api/agent/service_evaluation         表单+文件 → 服务评测
  POST /api/agent/service_upgrade_advice     表单 → 成果升级建议
  POST /api/agent/scenario_intake               表单 → 想定场景追问（grill-me）
  POST /api/agent/aml_scenario_intake           表单 → 算法想定对话填表
  POST /api/agent/mcp_service_recommendation 表单 → MCP 服务推荐
  POST /api/agent/meta_app_validation        表单+文件 → 元应用数据验证
  POST /api/agent/aml_report                 文件/URL → AML 报告生成
  POST /api/agent/aml_model_evaluation       表单+文件/URL → AML 模型评测（支持数据适配）
  POST /api/agent/aml_auto_generate            表单+文件 → 算法模型想定式开发
  POST /api/agent/aml_algorithm_eval           文件+表单 → 算法模型确定性评测（非 LLM）
  POST /api/agent/meta_app/run               表单+数据文件 → 元应用执行
  POST /api/agent/capability_describe        表单 → 能力描述翻译（直接 LLM）
  POST /api/agent/capability_chat            表单 → 引导式问答（直接 LLM）
  POST /api/agent/custom                     JSON → 自定义 prompt 任务
  GET  /api/agent/tasks                      列出所有预定义任务
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from functools import partial
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel

from api.deps import build_agent, task_manager
from api.services.files import (
    _safe_filename,
    cleanup_paths,
    fetch_url_text,
    valid_reference_url,
    find_main_file,
    parse_dataset_file,
    paper_text_is_corrupt,
    read_paper_content,
    read_reference_text,
    resolve_file_or_url,
    resolve_project_dir,
    save_upload,
)
from api.services.sse import sse_response, event_to_legacy, _sse_line
from micro_agent.core.config import config
from micro_agent.core.llm import LLM
from micro_agent.core.mcp_agent import MCPAgent
from micro_agent.core.schema import AgentEvent
from micro_agent.meta_app import PublishedMetaAppError, load_published_artifact
from micro_agent.simulation.artifact_runtime import run_artifact
from micro_agent.task.base import get_task, list_tasks, render_prompt
from micro_agent.data_file import DataFileError, FileRegistry
from micro_agent.tool.mcp.connection import ServerConfig

import tasks.builtin  # noqa: F401

router = APIRouter(prefix="/api/agent", tags=["agent"])

WORKSPACE = str(config.workspace)


def _restore_python_filename(saved: Path, project_dir: str, original: str | None) -> None:
    """Keep source module names stable after adding a unique upload prefix."""
    if saved.suffix.lower() != ".py":
        return
    copied = Path(project_dir) / saved.name
    target = Path(project_dir) / _safe_filename(original, "source.py")
    if copied != target and copied.is_file():
        copied.rename(target)


# ============================================================
#  端点：代码分析
# ============================================================

@router.post("/code_analysis")
async def code_analysis(file: UploadFile = File(...)):
    run_dir = Path(WORKSPACE) / "temp" / "mcp_analysis" / uuid.uuid4().hex
    saved = await save_upload(file, run_dir)
    project_dir = resolve_project_dir(saved, run_dir)
    _restore_python_filename(saved, project_dir, file.filename)
    main_code = find_main_file(project_dir)
    output_dir = run_dir / "result"
    output_dir.mkdir(parents=True, exist_ok=True)

    prompt = render_prompt(
        "code_analysis.md.j2",
        workspace=WORKSPACE, input_dir=project_dir, main_code=main_code,
        temp_dir=str(output_dir), function_info_path="function.json",
    )
    agent, _ = await build_agent(name="code_analysis", system_prompt=get_task("code_analysis").system_prompt)
    ctx = await task_manager.submit(agent, prompt)

    return await sse_response(
        ctx,
        output_files=[{"name": "function", "file": str(output_dir / "function.json")}],
        cleanup=partial(cleanup_paths, str(run_dir)),
    )


# ============================================================
#  端点：服务封装（支持会话记忆 + Skills + RAG）
# ============================================================

_packaging_retriever = None


async def _get_packaging_retriever():
    """延迟初始化服务封装知识库检索器（模块级单例）。"""
    if not config.rag.enabled:
        return None
    global _packaging_retriever
    if _packaging_retriever is not None:
        return _packaging_retriever

    knowledge_dir = Path(config.workspace) / "knowledge" / "service_packaging"
    if not knowledge_dir.exists():
        return None

    from micro_agent.core.rag.embedding import EmbeddingRetriever
    _packaging_retriever = EmbeddingRetriever(
        model=config.rag.embedding_model,
        chunk_size=config.rag.chunk_size,
        api_key=config.llm.api_key,
        base_url=config.llm.base_url,
    )
    await _packaging_retriever.load_directory(knowledge_dir)
    return _packaging_retriever


@router.post("/service_packaging")
async def service_packaging(
    file: UploadFile = File(...),
    session_id: Optional[str] = Form(default=None),
    domain: str = Form(default=""),
    clinical_scope: str = Form(default=""),
    input_summary: str = Form(default=""),
    packaging_spec: str = Form(default=""),
):
    spec = None
    if packaging_spec:
        try:
            spec = json.loads(packaging_spec)
            if not isinstance(spec, dict) or not isinstance(spec.get("tools"), list):
                raise ValueError("tools 必须是数组")
            if len(packaging_spec) > 30000:
                raise ValueError("想定内容过长")
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, f"封装想定格式错误: {exc}") from exc
    run_dir = Path(WORKSPACE) / "temp" / "mcp_packages" / uuid.uuid4().hex
    saved = await save_upload(file, run_dir)
    project_dir = resolve_project_dir(saved, run_dir)
    _restore_python_filename(saved, project_dir, file.filename)
    main_code = find_main_file(project_dir)
    output_dir = str(run_dir / "output")

    try:
        retriever = await _get_packaging_retriever()
    except Exception as exc:
        logger.warning("服务封装知识检索不可用，继续使用封装 Skill: {}", exc)
        retriever = None

    skill_names = ["mcp_protocol", "docker_packaging", "code_analysis_patterns"]
    if domain == "clinical":
        skill_names.append("domain_clinical")
    llm_profile = "reasoning"

    agent, sid = await build_agent(
        name="service_packaging",
        system_prompt=get_task("service_packaging").system_prompt,
        max_steps=40,
        llm_profile=llm_profile,
        enable_session=True,
        session_id=session_id,
        skills=skill_names,
        retriever=retriever,
    )

    components_meta = {
        "skills": skill_names,
        "llm_profile": llm_profile,
        "llm_model": config.get_llm(llm_profile).model,
        "rag_ready": retriever is not None and len(retriever._docs) > 0,
        "rag_docs_count": len(retriever._docs) if retriever else 0,
        "memory_loaded": len(agent.memory) if sid and session_id else 0,
        "session_id": sid,
        "session_resumed": bool(session_id),
    }

    prompt = render_prompt(
        "service_packaging.md.j2",
        workspace=WORKSPACE, input_dir=project_dir, main_code=main_code,
        output_dir=output_dir, temp_dir=str(run_dir / "analysis"), function_info_path="",
    )
    if spec:
        prompt += (
            "\n\n以下是用户确认的封装想定。只封装源码里实际存在的函数；若函数不存在或参数无法对应，"
            "明确报错并停止，不得编造实现或成功产物。工具名称、描述和参数应与本想定一致。"
            "在输出目录写入 mcp-manifest.json，包含想定及实际生成的工具信息。"
            "\n封装想定 JSON：\n" + json.dumps(spec, ensure_ascii=False)
        )
    if domain == "clinical":
        prompt += (
            "\n\n临床服务封装要求：只封装源代码实际具备的计算能力，不补造医学公式、参数或结论。"
            "保留原始输入输出名称、单位、适用人群、限制和资料来源；资料不足时明确标注待核对。"
            "不得在服务包中保存患者身份信息。"
            f"\n临床适用范围：{clinical_scope[:1000] or '未提供'}"
            f"\n输入输出说明：{input_summary[:1000] or '未提供'}"
        )
    ctx = await task_manager.submit(agent, prompt)

    return await sse_response(
        ctx,
        zip_dir=output_dir,
        cleanup=partial(cleanup_paths, str(run_dir)),
        session_id=sid,
        components_meta=components_meta,
    )


# ============================================================
#  端点：MCP 测试
# ============================================================

@router.post("/mcp_test")
async def mcp_test(message: str = Form(...), server_url: str = Form(...)):
    prompt = render_prompt("mcp_test.md.j2", message=message, workspace=WORKSPACE)
    agent, _ = await build_agent(name="mcp_test", system_prompt=get_task("mcp_test").system_prompt, use_mcp=True)
    assert isinstance(agent, MCPAgent)
    await agent.connect(ServerConfig(connection_type="sse", server_url=server_url))
    ctx = await task_manager.submit(agent, prompt)

    return await sse_response(
        ctx,
        output_files=[{"name": "mcp_server_list", "file": f"{WORKSPACE}/temp/mcp_server_list.md"}],
    )


# ============================================================
#  端点：服务评测
# ============================================================

@router.post("/service_evaluation")
async def service_evaluation(
    service_name: str = Form(...),
    metrics: str = Form(...),
    file_url: str = Form(default=None),
    data_file: UploadFile = File(None),
):
    metrics_list = json.loads(metrics) if metrics.startswith("[") else [m.strip() for m in metrics.split(",")]

    zip_filename = ""
    if (data_file and data_file.filename) or (file_url and file_url.strip()):
        saved = await resolve_file_or_url(data_file, file_url, Path(WORKSPACE) / "temp")
        zip_filename = str(saved)

    prompt = render_prompt(
        "service_evaluation.md.j2",
        service_name=service_name, metrics_list=metrics_list,
        zip_filename=zip_filename, base_url="https://fdueblab.cn",
        service_info="{}", workspace=WORKSPACE,
    )
    agent, _ = await build_agent(name="service_evaluation", system_prompt=get_task("service_evaluation").system_prompt)
    ctx = await task_manager.submit(agent, prompt)

    return await sse_response(
        ctx,
        output_files=[{"name": "evaluation_result", "file": f"{WORKSPACE}/temp/evaluation_result.json"}],
        cleanup=partial(cleanup_paths, zip_filename) if zip_filename else None,
    )


# ============================================================
#  端点：成果升级建议
# ============================================================

@router.post("/service_upgrade_advice")
async def service_upgrade_advice(
    service_name: str = Form(...),
    service_type: str = Form(default=""),
    domain: str = Form(default=""),
    industry: str = Form(default=""),
    scenario: str = Form(default=""),
    technology: str = Form(default=""),
    status: str = Form(default=""),
    number: str = Form(default="0"),
    norm_summary: str = Form(default=""),
    source_summary: str = Form(default=""),
    code_snippet: str = Form(default=""),
):
    prompt = render_prompt(
        "service_upgrade_advice.md.j2",
        service_name=service_name,
        service_type=service_type,
        domain=domain,
        industry=industry,
        scenario=scenario,
        technology=technology,
        status=status,
        number=number,
        norm_summary=norm_summary or "暂无评测数据",
        source_summary=source_summary or "暂无描述",
        code_snippet=code_snippet or "",
        workspace=WORKSPACE,
    )
    agent, _ = await build_agent(
        name="service_upgrade_advice",
        system_prompt=get_task("service_upgrade_advice").system_prompt,
    )
    ctx = await task_manager.submit(agent, prompt)

    return await sse_response(
        ctx,
        output_files=[{
            "name": "upgrade_advice_result",
            "file": f"{WORKSPACE}/temp/upgrade_advice_result.json",
        }],
    )


# ============================================================
#  端点：想定场景追问（grill-me，一次一问）
# ============================================================

@router.post("/scenario_intake")
async def scenario_intake(
    message: str = Form(...),
    domain: str = Form(...),
    session_id: Optional[str] = Form(default=None),
):
    from micro_agent.scenario import ScenarioDomainError, run_scenario_intake_turn

    try:
        result = await run_scenario_intake_turn(
            message=message,
            domain=domain,
            session_id=session_id or None,
        )
        return {"success": True, **result}
    except ScenarioDomainError as e:
        logger.error(f"scenario_intake 领域参数错误: {e}")
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        logger.error(f"scenario_intake 失败: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


# ============================================================
#  端点：算法想定对话填表（自然语言 → formDraft）
# ============================================================

@router.post("/aml_scenario_intake")
async def aml_scenario_intake(
    message: str = Form(...),
    domain: str = Form(default="generic"),
    session_id: Optional[str] = Form(default=None),
    partial_form: str = Form(default=""),
    dictionary_snapshot: str = Form(default=""),
    followup_count: str = Form(default="0"),
):
    from micro_agent.scenario import run_aml_scenario_intake_turn

    try:
        try:
            followup_n = int(followup_count or "0")
        except (TypeError, ValueError):
            followup_n = 0
        result = await run_aml_scenario_intake_turn(
            message=message,
            domain=domain,
            session_id=session_id or None,
            partial_form=partial_form or None,
            dictionary_snapshot=dictionary_snapshot or None,
            followup_count=followup_n,
        )
        return {"success": True, **result}
    except Exception as e:
        logger.error(f"aml_scenario_intake 失败: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


# ============================================================
#  端点：MCP 服务推荐
# ============================================================

@router.post("/mcp_service_recommendation")
async def mcp_service_recommendation(
    message: str = Form(...),
    service_type: str = Form(...),
    scenario_summary: str = Form(default=""),
    scenario_parsed: str = Form(default=""),
    user_remark: str = Form(default=""),
    session_id: Optional[str] = Form(default=None),
):
    prompt = render_prompt(
        "mcp_service_recommendation.md.j2",
        message=message,
        service_type=service_type,
        workspace=WORKSPACE,
        scenario_summary=scenario_summary,
        scenario_parsed=scenario_parsed,
        user_remark=user_remark,
    )
    agent, resolved_session = await build_agent(
        name="mcp_service_recommendation",
        system_prompt=get_task("mcp_service_recommendation").system_prompt,
        use_mcp=True,
        enable_session=bool(session_id),
        session_id=session_id or None,
    )
    assert isinstance(agent, MCPAgent)
    # MCP stdio 默认仅传一份安全子集环境，需显式把 DB_*/MYSQL_* 叠加上去，
    # 否则 mysql_server 子进程读不到 ioeb-dev 连接配置。
    from mcp.client.stdio import get_default_environment

    stdio_env = {
        **get_default_environment(),
        **{k: v for k, v in os.environ.items()
           if k.startswith(("DB_", "MYSQL_"))},
    }
    try:
        await asyncio.wait_for(
            agent.connect(ServerConfig(
                connection_type="stdio",
                command=sys.executable,
                args=["-m", "app.mcp.mysql_server.server"],
                env=stdio_env,
                server_id="mysql_server",
            )),
            timeout=25.0,
        )
    except asyncio.TimeoutError:
        logger.error("mcp_service_recommendation: MCP 连接超时")
        raise HTTPException(
            status_code=503,
            detail="MCP 服务连接超时（mysql_server），请检查运行环境或稍后重试",
        ) from None
    except Exception as e:
        logger.error(f"mcp_service_recommendation: MCP 连接失败: {e}")
        raise HTTPException(
            status_code=503,
            detail=f"MCP 服务连接失败: {e}",
        ) from e
    ctx = await task_manager.submit(agent, prompt)

    output_file = f"{WORKSPACE}/temp/mcp_recommendation_result.json"
    return await sse_response(
        ctx,
        output_files=[{"name": "recommendation_result", "file": output_file}],
        cleanup=partial(cleanup_paths, output_file),
        session_id=resolved_session,
    )


# ============================================================
#  端点：元应用数据验证
# ============================================================

@router.post("/meta_app_validation")
async def meta_app_validation(
    meta_app_api: str = Form(...),
    metrics: str = Form(...),
    file_url: str = Form(default=None),
    data_file: UploadFile = File(None),
):
    metrics_list = json.loads(metrics) if metrics.startswith("[") else [m.strip() for m in metrics.split(",")]
    valid_metrics = {"查全率", "查准率", "计算效率"}
    for m in metrics_list:
        if m not in valid_metrics:
            raise HTTPException(400, f"无效的评测指标: {m}。有效指标为: {', '.join(valid_metrics)}")

    saved = await resolve_file_or_url(data_file, file_url, Path(WORKSPACE))
    zip_filename = str(saved)

    prompt = render_prompt(
        "meta_app_validation.md.j2",
        meta_app_api=meta_app_api, metrics_list=metrics_list,
        zip_filename=zip_filename, workspace=WORKSPACE,
    )
    agent, _ = await build_agent(name="meta_app_validation", system_prompt=get_task("meta_app_validation").system_prompt)
    ctx = await task_manager.submit(agent, prompt)

    output_file = f"{WORKSPACE}/temp/validation_result.json"
    return await sse_response(
        ctx,
        output_files=[{"name": "validation_result", "file": output_file}],
        cleanup=partial(cleanup_paths, zip_filename, output_file),
    )


# ============================================================
#  端点：AML 报告生成
# ============================================================

@router.post("/aml_report")
async def aml_report(
    file_url: str = Form(default=None),
    file: UploadFile = File(None),
):
    saved = await resolve_file_or_url(file, file_url, Path(WORKSPACE))

    prompt = render_prompt("aml_report.md.j2", workspace=WORKSPACE, input_dir=str(saved))
    agent, _ = await build_agent(
        name="aml_report",
        system_prompt=get_task("aml_report").system_prompt,
        use_mcp=True,
    )
    assert isinstance(agent, MCPAgent)
    await agent.connect(ServerConfig(
        connection_type="stdio", command="python",
        args=["-m", "app.mcp.aml_server.server"], server_id="aml_server",
    ))
    await agent.connect(ServerConfig(
        connection_type="stdio", command="python",
        args=["-m", "app.mcp.deepseek_server.server"], server_id="deepseek_server",
    ))
    ctx = await task_manager.submit(agent, prompt)

    output_file = f"{WORKSPACE}/temp/aml_report.md"
    return await sse_response(
        ctx,
        output_files=[{"name": "report", "file": output_file}],
        cleanup=partial(cleanup_paths, str(saved), output_file),
    )


# ============================================================
#  端点：AML 模型技术评测（支持数据适配）
# ============================================================

@router.post("/aml_model_evaluation")
async def aml_model_evaluation(
    model_name: str = Form(...),
    metrics: str = Form(...),
    file_url: str = Form(default=None),
    data_file: UploadFile = File(None),
    dataset_type: str = Form(default="1"),
    enable_adaptation: str = Form(default="true"),
):
    metrics_list = json.loads(metrics) if metrics.startswith("[") else [m.strip() for m in metrics.split(",")]
    valid_metrics = {"privacy", "safety-fingerprint", "safety-watermark", "fairness", "robustness", "explainability"}
    for m in metrics_list:
        if m not in valid_metrics:
            raise HTTPException(400, f"无效的评测指标: {m}。有效指标为: {', '.join(valid_metrics)}")

    saved = await resolve_file_or_url(data_file, file_url, Path(WORKSPACE))
    zip_filename = str(saved)

    use_adaptation = enable_adaptation.lower() == "true"

    if use_adaptation:
        from tasks.aml_model_evaluation import build_aml_evaluation_prompt_with_adaptation
        prompt = build_aml_evaluation_prompt_with_adaptation(
            model_name=model_name,
            data_info={
                "dataset_type": dataset_type,
                "data_path": zip_filename,
                "data_url": file_url or "",
            },
            metrics_list=metrics_list,
            workspace=WORKSPACE,
        )
        logger.info("使用数据适配模式的 AML 模型技术评测")
    else:
        prompt = render_prompt(
            "aml_model_evaluation.md.j2",
            model_name=model_name, zip_filename=zip_filename,
            metrics_str=", ".join(metrics_list), workspace=WORKSPACE,
        )
        logger.info("使用标准模式的 AML 模型技术评测")

    mcp_url = os.getenv("PROJECT_4_MCP", "")
    agent, _ = await build_agent(
        name="aml_model_evaluation",
        system_prompt=get_task("aml_model_evaluation").system_prompt,
        use_mcp=True,
    )
    assert isinstance(agent, MCPAgent)
    if mcp_url:
        await agent.connect(ServerConfig(
            connection_type="sse", server_url=mcp_url, server_id="project_4_mcp",
        ))
    if use_adaptation:
        import sys
        adaptation_server = Path(config.workspace) / "mcp_servers" / "data_adaptation_server" / "server.py"
        if adaptation_server.exists():
            await agent.connect(ServerConfig(
                connection_type="stdio",
                command=sys.executable,
                args=[str(adaptation_server)],
                server_id="data_adaptation_mcp",
            ))
            logger.info("已连接数据适配 MCP 服务器")
        else:
            logger.warning(f"数据适配 MCP 服务器不存在: {adaptation_server}，跳过（需部署后启用）")

    ctx = await task_manager.submit(agent, prompt)

    output_file = f"{WORKSPACE}/temp/model_evaluation_result.json"
    return await sse_response(
        ctx,
        output_files=[{"name": "evaluation_result", "file": output_file}],
        cleanup=partial(cleanup_paths, zip_filename, output_file),
    )


# ============================================================
#  端点：算法模型想定式开发（支持会话记忆 + Skills + RAG）
# ============================================================

_aml_retrievers = {}

AML_AUTO_GENERATE_SYSTEM_PROMPT = (
    "你是一个专业的AI算法工程师 Agent，能够根据用户需求自动生成高质量的算法模型代码。"
    "请使用可用的工具完成代码生成与质量分析任务，完成后使用 terminate 工具返回最终结果。"
    "当用户提供了「相关资料」（论文、专利、开源代码、网址等）时，你应当："
    "1) 参考这些资料中的思路与方法，但严禁逐行照搬其代码或受专利保护的具体实现；"
    "2) 主动进行差异化创新（如改进结构、替换关键步骤、优化策略、结合多种方法），"
    "确保产出与参考资料有实质性区别，规避知识产权与专利侵权争议；"
    "3) 在最终结果中清晰说明参考了什么、新增了什么、提升了什么，以及相比现有算法的特点与优势。"
)


async def _get_aml_retriever(domain: str = ""):
    """延迟初始化算法模型知识库检索器（模块级单例）。"""
    if not config.rag.enabled:
        return None
    key = "clinical" if domain == "clinical" else "general"
    if key in _aml_retrievers:
        return _aml_retrievers[key]

    folder = "clinical_auto_generate" if key == "clinical" else "aml_auto_generate"
    knowledge_dir = Path(config.workspace) / "knowledge" / folder
    if not knowledge_dir.exists():
        logger.warning(f"aml_auto_generate 知识库目录不存在: {knowledge_dir}")
        return None

    from micro_agent.core.rag.embedding import EmbeddingRetriever
    retriever = EmbeddingRetriever(
        model=config.rag.embedding_model,
        chunk_size=config.rag.chunk_size,
        api_key=config.llm.api_key,
        base_url=config.llm.base_url,
    )
    await retriever.load_directory(knowledge_dir)
    _aml_retrievers[key] = retriever
    return retriever


@router.post("/reference_preview")
async def reference_preview(file: UploadFile = File(...)):
    """Return extracted text so a researcher can check formulas before generation."""
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in (".pdf", ".docx"):
        raise HTTPException(400, "主资料仅支持 PDF 或 DOCX")
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(400, "资料大小不能超过 10 MB")
    await file.seek(0)
    saved = await save_upload(file, Path(WORKSPACE) / "temp" / "references")
    try:
        extracted = read_paper_content(str(saved))
        if not extracted.strip() or not any(char.isalnum() for char in extracted):
            raise HTTPException(422, "未提取到可用正文；扫描件请先进行 OCR 后再上传")
        if paper_text_is_corrupt(extracted):
            raise HTTPException(422, "PDF 字体编码导致文字或公式无法可靠提取；请使用 OCR 生成可搜索 PDF 后重试，并核对原页")
        return {"filename": file.filename, "text": extracted[:30000], "truncated": len(extracted) > 30000}
    finally:
        cleanup_paths(saved)


@router.post("/aml_auto_generate")
async def aml_auto_generate(
    model_name: str = Form(...),
    free_narrative: str = Form(...),
    domain: str = Form(""),
    clinical_task: str = Form(""),
    generation_mode: str = Form("new_design"),
    industry: str = Form(""),
    scenario: str = Form(""),
    technology: str = Form(""),
    file: UploadFile = File(None),
    dataset_file: UploadFile = File(None),
    algorithm_category: str = Form(""),
    category_params: str = Form(""),
    reference_files: list[UploadFile] = File(default=[]),
    reference_urls: str = Form(""),
    reference_notes: str = Form(""),
    resume_token: str = Form(""),
    session_id: Optional[str] = Form(default=None),
):
    from tasks.aml_auto_generate import build_aml_auto_generate_prompt

    cleanup_files: list[str] = []
    paper_content = ""
    dataset_info: dict = {}
    reference_materials = ""
    dataset_saved_path = ""

    try:
        if file and file.filename:
            ext = os.path.splitext(file.filename)[1].lower()
            if ext not in (".pdf", ".docx"):
                raise HTTPException(400, f"不支持的文件类型: {ext}。仅支持 .pdf / .docx")
            saved = await save_upload(file, Path(WORKSPACE))
            cleanup_files.append(str(saved))
            paper_content = read_paper_content(str(saved))
            if domain == "clinical" and generation_mode == "reproduce" and not paper_content.strip():
                raise HTTPException(422, "主资料未提取到正文，请先检查 PDF 文本层或进行 OCR")
            if domain == "clinical" and generation_mode == "reproduce" and paper_text_is_corrupt(paper_content):
                raise HTTPException(422, "主资料包含无法可靠识别的字符，请先进行 OCR 或提供可搜索 PDF")
            logger.info(f"描述文件已保存并提取文本 ({len(paper_content)} 字符)")

        if dataset_file and dataset_file.filename:
            ds_ext = os.path.splitext(dataset_file.filename)[1].lower()
            if ds_ext not in (".csv", ".xlsx", ".xls", ".json", ".txt", ".pdf"):
                raise HTTPException(400, f"不支持的数据集格式: {ds_ext}")
            ds_saved = await save_upload(dataset_file, Path(WORKSPACE) / "temp")
            cleanup_files.append(str(ds_saved))
            dataset_saved_path = str(ds_saved)
            dataset_info = parse_dataset_file(str(ds_saved))
            logger.info(f"数据集文件已解析: {dataset_info.get('format', '?')}, "
                        f"rows={dataset_info.get('total_rows', '?')}")

        parsed_category_params = _parse_json_form(category_params) or {}

        # 处理用户提供的「相关资料」：文件 + URL + 备注，汇总为参考文本
        reference_sections: list[str] = []
        ref_keywords: list[str] = []
        if reference_files:
            for rf in reference_files:
                if not rf or not getattr(rf, "filename", None):
                    continue
                try:
                    ref_saved = await save_upload(rf, Path(WORKSPACE) / "temp" / "references")
                    cleanup_files.append(str(ref_saved))
                    ref_text = read_reference_text(str(ref_saved), max_chars=12000 if domain == "clinical" and generation_mode == "reproduce" else 4000)
                    if domain == "clinical" and generation_mode == "reproduce" and not ref_text.strip():
                        raise HTTPException(422, f"补充资料 {rf.filename} 未提取到正文")
                    if domain == "clinical" and generation_mode == "reproduce" and paper_text_is_corrupt(ref_text):
                        raise HTTPException(422, f"补充资料 {rf.filename} 含无法可靠识别的字符，请先进行 OCR")
                    if ref_text.strip():
                        reference_sections.append(
                            f"【资料文件：{rf.filename}】\n{ref_text}"
                        )
                        ref_keywords.append(os.path.splitext(rf.filename)[0])
                    logger.info(f"参考资料文件已提取: {rf.filename} ({len(ref_text)} 字符)")
                except HTTPException:
                    raise
                except Exception as e:
                    logger.warning(f"处理参考资料文件失败 ({getattr(rf, 'filename', '?')}): {e}")

        url_list = _parse_json_form(reference_urls) or []
        if isinstance(url_list, str):
            url_list = [url_list]
        references_dir = Path(WORKSPACE) / "temp" / "references"
        for url_idx, url in enumerate(url_list):
            if not url:
                continue
            if not valid_reference_url(str(url)):
                raise HTTPException(status_code=400, detail="参考网址仅支持 DOI、PubMed、PMC、arXiv、Google Patents 和 ClinicalTrials.gov 的 HTTPS 地址；其他来源请上传 PDF 或 DOCX")
            url_text = await fetch_url_text(str(url))
            if url_text.strip():
                reference_sections.append(f"【参考网址：{url}】\n{url_text}")
                # URL 抓取文本落盘，供步骤 5.5 IP 相似度比对使用
                references_dir.mkdir(parents=True, exist_ok=True)
                url_file = references_dir / f"url_{url_idx}.txt"
                url_file.write_text(url_text[:8000], encoding="utf-8")
                cleanup_files.append(str(url_file))
            else:
                reference_sections.append(f"【参考网址：{url}】（未能抓取内容，请仅作链接参考）")
            ref_keywords.append(str(url))

        if reference_notes.strip():
            reference_sections.append(f"【用户参考说明】\n{reference_notes.strip()}")

        if reference_sections:
            reference_materials = "\n\n".join(reference_sections)
            logger.info(f"已汇总参考资料 {len(reference_sections)} 项，共 {len(reference_materials)} 字符")

        if domain == "clinical" and generation_mode not in ("reproduce", "new_design"):
            raise HTTPException(400, "临床生成模式无效")
        retriever = await _get_aml_retriever(domain)

        # Skill 匹配：通过 SkillRegistry 元数据自动选择（含 always_for）
        skill_names = _resolve_skills_for_category(
            algorithm_category, parsed_category_params, free_narrative,
            model_name=model_name,
        )
        if domain == "clinical" and "domain_clinical" not in skill_names:
            skill_names.append("domain_clinical")
        if domain == "clinical":
            skill_names = [name for name in skill_names if name not in {
                "financial_risk_modeling", "financial_timeseries", "trade_compliance",
            }]
            if generation_mode == "reproduce":
                skill_names = ["domain_clinical", "clinical_paper_evidence",
                               "clinical_score_reproduction", "clinical_reproduction_validation"]
        logger.info(f"自动匹配 Skill: {skill_names}")

        # RAG 预检索：用聚焦查询代替完整 prompt，提高检索精度
        rag_context = ""
        rag_docs = []
        built_in_sources = []
        if retriever:
            rag_parts = [model_name, algorithm_category, free_narrative[:200]]
            cat_labels = parsed_category_params.get("labels") or []
            if cat_labels:
                rag_parts.extend(str(l) for l in cat_labels)
            if ref_keywords:
                rag_parts.extend(ref_keywords[:5])
            rag_query = " ".join(p for p in rag_parts if p)
            rag_docs = await retriever.retrieve(rag_query, top_k=5)
            if rag_docs:
                rag_context = "\n---\n".join(
                    f"[{d.source}] {d.content}" for d in rag_docs
                )
                logger.info(
                    f"RAG 预检索命中 {len(rag_docs)} 篇文档: "
                    f"{[d.source for d in rag_docs]}"
                )
        if domain == "clinical" and not rag_context:
            knowledge_dir = Path(config.workspace) / "knowledge" / "clinical_auto_generate"
            built_in_sources = [path.name for path in sorted(knowledge_dir.glob("*.md"))[:5]]
            rag_context = "\n---\n".join(
                f"[{path.name}] {path.read_text(encoding='utf-8')[:1800]}"
                for path in sorted(knowledge_dir.glob("*.md"))[:5]
            )[:7000]

        llm_profile = "reasoning"

        # 写入外部评测输入元数据（步骤 5.5：Agent 通过 bash 调用评测 CLI 时使用）
        eval_inputs_name = f"aml_eval_inputs_{uuid.uuid4().hex[:8]}.json"
        eval_inputs_path = Path(WORKSPACE) / "temp" / eval_inputs_name
        eval_inputs_path.parent.mkdir(parents=True, exist_ok=True)
        eval_inputs_path.write_text(
            json.dumps(
                {
                    "algorithm_category": algorithm_category,
                    "category_params": parsed_category_params,
                    "constraints": list(parsed_category_params.get("constraints") or []),
                    "dataset_path": dataset_saved_path,
                    "references_dir": (
                        str(references_dir) if reference_sections else ""
                    ),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cleanup_files.append(str(eval_inputs_path))

        agent, sid = await build_agent(
            name="aml_auto_generate",
            system_prompt=(
                "你是临床算法工程师。仅根据有出处的公式、参数与适用条件生成算法；"
                "资料不全时明确报告缺口，不得虚构临床效果。"
                "论文复现必须保持原公式及参数，不自动改动算法。"
                "用工具完成代码生成及质量分析，结束时调用 terminate。"
                if domain == "clinical" else AML_AUTO_GENERATE_SYSTEM_PROMPT
            ),
            max_steps=40,
            llm_profile=llm_profile,
            enable_session=True,
            session_id=session_id,
            skills=skill_names,
            retriever=retriever,
        )

        components_meta = {
            "skills": skill_names,
            "llm_profile": llm_profile,
            "llm_model": config.get_llm(llm_profile).model,
            "rag_ready": retriever is not None and len(retriever._docs) > 0,
            "rag_docs_count": len(retriever._docs) if retriever else 0,
            "rag_prequery_hits": len(rag_docs) if retriever and rag_context else 0,
            "memory_loaded": len(agent.memory) if sid and session_id else 0,
            "session_id": sid,
            "session_resumed": bool(session_id),
            "generation_evidence": {
                "dataset": {
                    "submitted": bool(dataset_file and dataset_file.filename),
                    "parsed": bool(dataset_info and not str(dataset_info.get("raw_text", "")).startswith("(")),
                    "format": dataset_info.get("format"),
                    "rows": dataset_info.get("total_rows"),
                    "columns": len(dataset_info.get("columns") or []),
                    "usage": "字段及样例用于生成提示；未执行参数训练" if dataset_info else "未提交训练数据",
                },
                "references": {
                    "user_materials": len(reference_sections),
                    "rag_hits": len(rag_docs),
                    "rag_sources": [str(doc.source) for doc in rag_docs],
                    "rag_snippets": [" ".join(str(doc.content).split())[:120] for doc in rag_docs],
                    "built_in_sources": built_in_sources,
                    "context_included": bool(rag_context),
                    "context_kind": "rag" if rag_docs else ("built_in" if rag_context else "none"),
                },
            },
        }

        output_path = f"{WORKSPACE}/temp/aml_generate_{uuid.uuid4().hex}.json"
        clinical_reproduction = domain == "clinical" and generation_mode == "reproduce"
        if clinical_reproduction:
            from api.services.clinical_runs import prepare_run
            run_folder = prepare_run(WORKSPACE, json.dumps([model_name, free_narrative, reference_materials,
                category_params, paper_content], ensure_ascii=False),
                saved if file and file.filename else None, resume_token)
            output_path = str(run_folder / "result.json")
            from api.services.clinical_document import extract_document
            await asyncio.to_thread(extract_document, run_folder)
        prompt = build_aml_auto_generate_prompt(
            model_name=model_name,
            free_narrative=free_narrative,
            workspace=WORKSPACE,
            industry=industry,
            scenario=scenario,
            technology=technology,
            paper_content=paper_content,
            dataset_info=dataset_info,
            algorithm_category=algorithm_category,
            category_params=parsed_category_params,
            rag_context=rag_context,
            reference_materials=reference_materials,
            project_root=str(Path(__file__).resolve().parents[2]),
            eval_inputs_path=str(eval_inputs_path),
            domain=domain,
            clinical_task=clinical_task,
            generation_mode=generation_mode,
            result_path=output_path,
        )

        if clinical_reproduction:
            from tasks.clinical_pipeline import ClinicalReproductionAgent
            agent = ClinicalReproductionAgent(agent.llm, run_folder)
        ctx = await task_manager.submit(agent, prompt)
        if clinical_reproduction:
            from api.services.clinical_runs import retain_outcome
            observer = asyncio.create_task(retain_outcome(ctx, run_folder))
            observer.add_done_callback(task_manager._consume_runner_result)

        output_files = [
            {"name": "aml_generate_result", "file": output_path},
        ]

        response = await sse_response(
            ctx,
            output_files=output_files,
            cleanup=None if clinical_reproduction else partial(cleanup_paths, *cleanup_files, output_path),
            session_id=sid,
            components_meta=components_meta,
        )
        if clinical_reproduction:
            response.headers["X-Clinical-Run"] = run_folder.name
        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"算法模型自动生成出错: {e}", exc_info=True)
        for fp in cleanup_files:
            if os.path.exists(fp):
                os.remove(fp)
        raise HTTPException(500, f"处理请求时出错: {e}")


@router.get("/clinical-runs/{token}")
async def clinical_run_status(token: str):
    from api.services.clinical_runs import run_path, read_json, atomic_json
    try:
        folder = run_path(WORKSPACE, token)
    except ValueError:
        raise HTTPException(404, "执行记录不存在")
    manifest = read_json(folder / "manifest.json")
    if not isinstance(manifest, dict):
        raise HTTPException(404, "执行记录不存在")
    ctx = task_manager.get(manifest.get("task_id", ""))
    if manifest.get("status") in {"running", "starting"} and ctx is None:
        manifest["status"] = "interrupted"
        atomic_json(folder / "manifest.json", manifest)
    return {"status": manifest.get("status"), "error": manifest.get("error"),
            "reused": manifest.get("reused", []),
            "result": read_json(folder / "delivery.json") if manifest.get("status") == "completed" else None}


def _resolve_skills_for_category(
    category: str,
    params: dict,
    narrative: str,
    model_name: str = "",
) -> list[str]:
    """通过 SkillRegistry 元数据匹配，自动选择适用的 Skill。

    无需硬编码任何 Skill 名称 —— 新增 Skill 只需在其目录下放 skill.toml
    声明 match 条件即可自动被发现。
    """
    from micro_agent.core.skill import SkillRegistry

    input_types = params.get("inputTypes") or []
    labels = params.get("labels") or []
    text_ctx = " ".join(
        filter(None, [model_name, narrative, *(str(l) for l in labels)])
    )
    logger.info(
        f"[Skill匹配] category={category!r}, input_types={input_types}, "
        f"labels={labels}, text_ctx_preview={text_ctx[:150]!r}"
    )
    logger.info(f"[Skill匹配] 已注册 Skill 列表: {SkillRegistry.list_skills()}")
    result = SkillRegistry.find_matching(
        task_name="aml_auto_generate",
        category=category,
        input_types=input_types,
        labels=labels,
        text_context=text_ctx,
    )
    logger.info(f"[Skill匹配] 匹配结果: {result}")
    return result


def _parse_json_form(value: str) -> list | dict | None:
    """安全解析 Form 中的 JSON 字符串，失败时返回 None。"""
    if not value or not value.strip():
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None


# ============================================================
#  端点：算法模型外部确定性评测（非 LLM，供前端/人工调用）
# ============================================================

@router.post("/aml_algorithm_eval")
async def aml_algorithm_eval(
    code: UploadFile = File(..., description="被测算法 .py 源码文件"),
    test: UploadFile = File(None, description="Agent 编写的测试文件（可选）"),
    algorithm_category: str = Form(""),
    category_params: str = Form(""),
    constraints: str = Form(""),
    dataset_file: UploadFile = File(None),
    reference_files: list[UploadFile] = File(default=[]),
):
    """对生成的算法模型执行确定性评测：反作弊扫描、约束校验、标签契约、
    独立子进程导入/测试执行、数据集 holdout 评测与基线对比、IP 代码相似度。"""
    from micro_agent.evaluation.evaluator import EvaluationInput, run_evaluation

    eval_root = Path(WORKSPACE) / "temp" / "eval" / uuid.uuid4().hex[:12]
    eval_root.mkdir(parents=True, exist_ok=True)

    if not code or not code.filename or not code.filename.lower().endswith(".py"):
        cleanup_paths(eval_root)
        raise HTTPException(400, "请上传 .py 格式的算法源码文件")

    try:
        from api.services.files import _safe_filename

        code_path = await save_upload(code, eval_root)
        # save_upload 会加时间戳前缀；恢复原始文件名，
        # 保证测试文件中的 `from {model}_algorithm import ...` 仍然成立
        orig_name = _safe_filename(code.filename, default="algorithm_under_test.py")
        if not orig_name.lower().endswith(".py"):
            orig_name += ".py"
        if code_path.name != orig_name:
            proper = eval_root / orig_name
            code_path = code_path.rename(proper)

        test_path = None
        if test and test.filename:
            test_path = await save_upload(test, eval_root)

        dataset_path = None
        if dataset_file and dataset_file.filename:
            dataset_path = await save_upload(dataset_file, eval_root)

        reference_texts: list[tuple[str, str]] = []
        for rf in reference_files or []:
            if not rf or not getattr(rf, "filename", None):
                continue
            rf_saved = await save_upload(rf, eval_root)
            text = read_reference_text(str(rf_saved))
            if text.strip():
                reference_texts.append((rf.filename, text))

        params = _parse_json_form(category_params) or {}
        if not isinstance(params, dict):
            params = {}
        cons_list: list[str] = []
        if constraints and constraints.strip():
            cons_list = [c.strip() for c in constraints.split(",") if c.strip()]
        elif isinstance(params.get("constraints"), list):
            cons_list = [str(c) for c in params["constraints"]]

        inp = EvaluationInput(
            code_path=code_path,
            test_path=test_path,
            algorithm_category=algorithm_category or "",
            category_params=params,
            constraints=cons_list,
            dataset_path=dataset_path,
            reference_texts=reference_texts,
            eval_dir=eval_root / "worker",
        )
        report = await run_evaluation(inp)
        logger.info(
            f"算法评测完成: verdict={report.get('verdict')}, "
            f"summary={report.get('summary')}"
        )
        return report
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"算法评测失败: {e}", exc_info=True)
        raise HTTPException(500, f"评测执行失败: {e}")
    finally:
        cleanup_paths(eval_root)


# ============================================================
#  端点：元应用执行
# ============================================================

@router.post("/meta_app/run")
async def meta_app_run(
    message: str = Form(default=""),
    meta_app_id: str = Form(...),
    input_files: list[UploadFile] = File(default=[]),
):
    try:
        artifact = await load_published_artifact(meta_app_id)
    except PublishedMetaAppError as exc:
        raise HTTPException(422, str(exc)) from exc

    registry = FileRegistry(Path(WORKSPACE) / "runtime_files", f"run_{uuid.uuid4().hex}")
    try:
        input_file_ids = [
            (await registry.register(upload)).file_id
            for upload in input_files if upload and upload.filename
        ]
    except DataFileError as exc:
        registry.cleanup()
        raise HTTPException(400, exc.payload()["error"]) from exc

    request = message.strip() or ("请读取所附数据文件并完成元应用任务。" if input_file_ids else "请根据任务契约完成元应用任务。")

    async def generate():
        yield _sse_line({"status": "start", "inputFileIds": input_file_ids})
        try:
            result = await run_artifact(
                artifact,
                request,
                prefer_golden_path=False,
                file_registry=registry if input_file_ids else None,
                input_file_ids=input_file_ids,
            )
        except Exception as exc:
            yield _sse_line({"error": str(exc)})
            return
        finally:
            registry.cleanup()

        for row in result.get("events") or []:
            if not isinstance(row, dict):
                continue
            event = AgentEvent(
                type=row.get("type") or "log",
                step=int(row.get("step") or 0),
                data=row.get("data") or {},
            )
            yield _sse_line(event_to_legacy(event))

        text_result = result.get("result")
        if text_result is not None and not isinstance(text_result, str):
            text_result = json.dumps(text_result, ensure_ascii=False)
        if not result.get("success"):
            yield _sse_line({"error": result.get("error") or "元应用执行失败"})

        yield _sse_line({
            "is_final_result": True,
            "final_results": {
                "text_result": text_result,
                "visualization_data": None,
                "file_result": None,
            },
        })

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


# ============================================================
#  端点：能力描述翻译（直接 LLM 调用）
# ============================================================

@router.post("/mcp_packaging_intake")
async def mcp_packaging_intake(
    message: str = Form(...),
    partial_form: str = Form(default="{}"),
    candidates: str = Form(default="[]"),
):
    """Suggest business intent fields; source functions remain user-confirmed."""
    if not message.strip() or len(message) > 4000:
        raise HTTPException(400, "请用 1 至 4000 字描述封装需求")
    try:
        form = json.loads(partial_form)
        functions = json.loads(candidates)
        if not isinstance(form, dict) or not isinstance(functions, list):
            raise ValueError("字段类型错误")
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "想定上下文格式错误") from exc
    prompt = (
        "你帮助用户将已有 Python 算法封装为 MCP 工具。请仅从用户的话中提炼业务意图，"
        "不要编造函数、参数或医学/业务结论，也不要选择要暴露的工具。"
        "只返回 JSON 对象，字段 updates（可含 service_name、scenario、target_users，后者是字符串数组）"
        "和 question（仍缺关键信息时的一句追问，否则为空字符串）。保留用户已有信息。\n"
        f"已有表单：{json.dumps(form, ensure_ascii=False)[:5000]}\n"
        f"源码函数候选：{json.dumps(functions, ensure_ascii=False)[:5000]}\n"
        f"用户的新描述：{message}"
    )
    try:
        response = await LLM(config.llm).complete([{"role": "user", "content": prompt}], temperature=0.2)
        raw = response.content.strip()
        if raw.startswith("```"):
            raw = "\n".join(line for line in raw.splitlines() if not line.strip().startswith("```"))
        parsed = json.loads(raw)
        updates = parsed.get("updates") or {}
        allowed = {"service_name", "scenario", "target_users"}
        updates = {key: value for key, value in updates.items() if key in allowed}
        for key in ("service_name", "scenario"):
            if key in updates and not isinstance(updates[key], str):
                updates.pop(key)
        if "target_users" in updates and not (isinstance(updates["target_users"], list) and all(isinstance(item, str) for item in updates["target_users"])):
            updates.pop("target_users")
        return {"updates": updates, "question": str(parsed.get("question") or "")[:500]}
    except (ValueError, TypeError) as exc:
        raise HTTPException(502, "想定助手返回内容无法解析") from exc


# ============================================================
#  端点：能力描述翻译（直接 LLM 调用）
# ============================================================

@router.post("/capability_describe")
async def capability_describe(
    capabilities: str = Form(...),
    context: str = Form(default=""),
):
    llm = LLM(config.llm)
    prompt = f"""你是一个技术到业务的翻译专家。以下是从代码中自动识别出的服务能力列表。
请将每个能力的技术描述转换为普通业务人员能够理解的中文描述。

服务信息：{context}

原始能力列表：
{capabilities}

请严格以JSON数组格式返回，每个元素包含：
- "name": 原始能力名称
- "friendlyName": 简洁的中文能力名称（2-6个字）
- "friendlyDesc": 一句话中文说明
- "friendlyInput": 通俗中文描述需要提供什么
- "friendlyOutput": 通俗中文描述会得到什么结果

只返回JSON数组，不要包含markdown代码块标记。"""

    try:
        resp = await llm.complete([{"role": "user", "content": prompt}], temperature=0.3)
        text = resp.content.strip()
        if text.startswith("```"):
            lines = [l for l in text.split("\n") if not l.strip().startswith("```")]
            text = "\n".join(lines)
        return {"success": True, "data": json.loads(text)}
    except json.JSONDecodeError:
        return {"success": True, "data": resp.content}
    except Exception as e:
        raise HTTPException(500, str(e))


# ============================================================
#  端点：引导式问答（直接 LLM 调用）
# ============================================================

@router.post("/capability_chat")
async def capability_chat(
    capabilities: str = Form(...),
    history: str = Form(default="[]"),
    context: str = Form(default=""),
):
    llm = LLM(config.llm)
    try:
        chat_history = json.loads(history)
    except json.JSONDecodeError:
        chat_history = []

    user_msgs = [m for m in chat_history if m.get("role") == "user"]
    current_round = len(user_msgs) + 1
    system_prompt = f"""你是一个友好的服务配置助手。

当前服务信息：{context}
已识别的服务能力：{capabilities}

你只有3轮对话机会，请遵循：
1. 每次只问一个问题，优先选择题或是/否问题
2. 不使用技术术语
3. 第3轮直接给出优化建议总结

当前是第{current_round}轮。"""
    if current_round >= 3:
        system_prompt += "\n请不要再提问，直接给出最终优化建议总结。"

    messages = [{"role": "system", "content": system_prompt}]
    for msg in chat_history:
        messages.append({"role": msg.get("role", "user"), "content": msg.get("content", "")})
    if not chat_history:
        messages.append({"role": "user", "content": "你好，请帮我看看这些服务能力是否合理。"})

    async def generate():
        try:
            resp = await llm.complete(messages, temperature=0.7)
            yield _sse_line({"type": "text", "content": resp.content})
            yield _sse_line({"type": "done"})
        except Exception as e:
            yield _sse_line({"type": "error", "message": str(e)})

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


# ============================================================
#  通用端点
# ============================================================

class CustomTaskRequest(BaseModel):
    prompt: str
    system_prompt: str = ""
    max_steps: int = 30
    use_mcp: bool = False
    mcp_servers: Optional[list[dict]] = None


@router.get("/tasks")
async def list_available_tasks():
    return [
        {"name": name, "config": get_task(name).__dict__}
        for name in list_tasks()
        if get_task(name)
    ]


@router.post("/custom")
async def run_custom_task(req: CustomTaskRequest):
    agent, _ = await build_agent(
        name="custom", system_prompt=req.system_prompt,
        max_steps=req.max_steps, use_mcp=req.use_mcp,
    )
    if req.use_mcp and req.mcp_servers:
        assert isinstance(agent, MCPAgent)
        for srv in req.mcp_servers:
            await agent.connect(ServerConfig(**srv))

    ctx = await task_manager.submit(agent, req.prompt)
    return await sse_response(ctx)
