"""Memory Palace Phase 1 CLI 入口。"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys

from .pipeline import MemoryPalacePipeline


def _build_pipeline(args: argparse.Namespace) -> MemoryPalacePipeline:
    if args.provider == "openai":
        return MemoryPalacePipeline.from_openai_config(
            args.vault,
            config_path=args.model_config,
            trace_dir=args.trace_dir,
        )
    return MemoryPalacePipeline(args.vault)


def _load_eval_module(repo_root: Path):
    eval_script = repo_root / "eval" / "run_eval.py"
    if not eval_script.is_file():
        raise FileNotFoundError(f"未找到评测脚本: {eval_script}")
    spec = importlib.util.spec_from_file_location("memory_palace_phase1_eval", eval_script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memory-palace-p1", description="Memory Palace Phase 1 静态样本 MVP CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--vault", required=True, help="Obsidian Markdown 核心记忆库目录")
        p.add_argument("--provider", choices=("local", "openai"), default="local", help="提取与问答模式")
        p.add_argument("--model-config", default=None, help="OpenAI-Compatible 本机模型配置 JSON 路径")
        p.add_argument("--trace-dir", default=None, help="LLM 脱敏调用日志输出目录")

    p_build = sub.add_parser("build", help="从静态聊天样本构建核心记忆库")
    add_common(p_build)
    p_build.add_argument("--input", required=True, help="静态聊天样本路径（.jsonl 或原始文本）")
    p_build.add_argument("--max-slice-chars", type=int, default=4000, help="单分片字符上限")

    p_query = sub.add_parser("query", help="向核心记忆库发起单次检索与问答")
    add_common(p_query)
    p_query.add_argument("--question", required=True, help="查询问题")
    p_query.add_argument("--top-k", type=int, default=3)
    p_query.add_argument("--max-context-chars", type=int, default=1500)

    p_update = sub.add_parser("update-memory", help="按 memory_id 定位更新单条记忆")
    p_update.add_argument("--vault", required=True)
    p_update.add_argument("--id", required=True, dest="memory_id")
    p_update.add_argument("--title", default=None)
    p_update.add_argument("--content", default=None)

    p_demo = sub.add_parser("run-demo", help="执行完整端到端构建、正负样本评测并导出全部运行日志")
    add_common(p_demo)
    p_demo.add_argument("--input", required=True, help="静态聊天样本路径")
    p_demo.add_argument("--questions", required=True, help="固定正负样本评测问题集 JSON 路径")
    p_demo.add_argument("--out-dir", required=True, help="运行日志与评测报告输出目录")
    p_demo.add_argument("--max-slice-chars", type=int, default=4000)

    args = parser.parse_args(argv)

    if args.command == "update-memory":
        pipe = MemoryPalacePipeline(args.vault)
        updated = pipe.update_memory(args.memory_id, title=args.title, content=args.content)
        print(json.dumps(updated.to_dict(), ensure_ascii=False, indent=2))
        return 0

    pipe = _build_pipeline(args)

    if args.command == "build":
        summary = pipe.ingest_and_build(args.input, max_slice_chars=args.max_slice_chars)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "query":
        res = pipe.answer(args.question, top_k=args.top_k, max_context_chars=args.max_context_chars)
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "run-demo":
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        build_summary = pipe.ingest_and_build(args.input, max_slice_chars=args.max_slice_chars)
        repo_root = Path(__file__).resolve().parents[2]
        eval_mod = _load_eval_module(repo_root)
        eval_report = eval_mod.evaluate_pipeline(
            pipe,
            Path(args.questions),
            output_json=out_dir / "eval_results.json",
            output_md=out_dir / "eval_results.md",
        )
        log_json, log_md = pipe.save_run_log(out_dir)
        summary = {
            "provider_mode": pipe.provider_mode,
            "build": {
                "message_count": build_summary["message_count"],
                "slice_count": build_summary["slice_count"],
                "total_memories": build_summary["total_memories"],
                "created": build_summary["created"],
                "updated": build_summary["updated"],
            },
            "eval_summary": eval_report.get("summary", {}),
            "artifacts": {
                "vault_dir": str(pipe.vault_dir),
                "run_log_json": str(log_json),
                "run_log_md": str(log_md),
                "eval_json": str(out_dir / "eval_results.json"),
                "eval_md": str(out_dir / "eval_results.md"),
            },
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
