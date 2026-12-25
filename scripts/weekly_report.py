#!/usr/bin/env python3
"""从 Prometheus 统计各 vLLM 模型的自然周用量及性能。仅使用 Python 3.9+ 标准库。"""
from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import html
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
WEEK = timedelta(days=7)
LABEL = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
USAGE = {
    "requests": "request_success_total",
    "input_tokens": "prompt_tokens_total",
    "output_tokens": "generation_tokens_total",
}
LATENCY = {
    "ttft": "time_to_first_token_seconds",
    "e2e": "e2e_request_latency_seconds",
    "itl": "inter_token_latency_seconds",
    "queue": "request_queue_time_seconds",
}
PERFORMANCE = {
    **{key + suffix: metric + suffix for key, metric in LATENCY.items() for suffix in ("_sum", "_count")},
    "decode_sum": "request_decode_time_seconds_sum",
    "generation_sum": "request_generation_tokens_sum",
    "generation_count": "request_generation_tokens_count",
    "p95_ttft": "time_to_first_token_seconds_bucket",
    "p95_e2e": "e2e_request_latency_seconds_bucket",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class QueryError(RuntimeError):
    """A connection or authentication failure affects all queries."""


def make_client(base, path, timeout):
    parsed = urlsplit(base)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or
            parsed.username is not None or parsed.query or parsed.fragment):
        raise ValueError("--url 须为不带凭据和参数的 HTTP(S) 服务地址")
    if not path.startswith("/") or path.startswith("//") or any(ch in path for ch in "?#"):
        raise ValueError("--query-path 须为绝对路径，例如 /api/prometheus/query")
    endpoint = base.rstrip("/") + path
    headers = {"Accept": "application/json"}
    token = os.environ.get("PROMETHEUS_BEARER_TOKEN") or os.environ.get("PROMETHEUS_TOKEN")
    if token:
        if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("携带 Bearer 令牌请使用 HTTPS 或本机代理")
        if not re.fullmatch(r"[!-~]+", token):
            raise ValueError("Bearer 令牌含有非法字符")
        headers["Authorization"] = "Bearer " + token
    opener = build_opener(NoRedirect())

    def lookup(expression, timestamp):
        url = endpoint + "?" + urlencode({"query": expression, "time": timestamp})
        try:
            with opener.open(Request(url, headers=headers), timeout=timeout) as response:
                payload = json.load(response)
        except HTTPError as exc:
            if exc.code in (400, 422):
                raise ValueError(f"查询被拒绝，HTTP {exc.code}") from None
            raise QueryError(f"指标接口返回 HTTP {exc.code}，请检查地址和认证") from None
        except (OSError, URLError, HTTPException):
            raise QueryError("无法连接指标接口或查询超时，请检查 --url 和 --timeout") from None
        except (UnicodeError, json.JSONDecodeError):
            raise QueryError("指标接口未返回 JSON，请检查 --query-path") from None
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ValueError("Prometheus 查询失败")
        if payload.get("warnings"):
            raise ValueError("Prometheus 警告可能缺少序列，已舍弃此指标")
        data = payload.get("data")
        if (not isinstance(data, dict) or data.get("resultType") != "vector"
                or not isinstance(data.get("result"), list)):
            raise ValueError("需要 Prometheus 即时向量")
        return data["result"]

    return lookup


def check_labels(groups, assignments):
    if ("model_name" not in groups or len(set(groups)) != len(groups)
            or any(not LABEL.fullmatch(k) or k.startswith("__") or k == "le" for k in groups)):
        raise ValueError("--group-by 须包含 model_name，不能重复或使用 le 和内部标签")
    labels = {}
    for item in assignments:
        key, sep, value = item.partition("=")
        if (not sep or not LABEL.fullmatch(key) or key.startswith("__") or key == "le"
                or key in labels or not value.isprintable()):
            raise ValueError("--label 需要唯一的 标签名=值，不能使用 le 和内部标签")
        labels[key] = value
    return labels


def expression(metric, groups, labels, seconds, timestamp):
    matchers = ",".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in labels.items())
    selector = "{" + matchers + "}" if matchers else ""
    # Pin the evaluation in PromQL too. Some dashboard proxies forward only query.
    delta = f"increase({metric}{selector}[{seconds}s] @ {timestamp})"
    buckets = metric.endswith("_bucket")
    keys = groups + ("le",) if buckets else groups
    aggregate = f"sum by ({', '.join(keys)}) ({delta})"
    return f"histogram_quantile(0.95, {aggregate})" if buckets else aggregate


def parse_vector(vector, groups):
    found = {}
    for sample in vector:
        try:
            tags = sample["metric"]
            if not isinstance(tags, dict):
                raise ValueError("标签格式异常")
            names = tuple(tags.get(k, "") for k in groups)
            if not all(isinstance(v, str) and v.isprintable() for v in names) or not tags.get("model_name"):
                raise ValueError("缺少有效的 model_name 或分组标签")
            if names in found:
                raise ValueError("同一模型分组出现多条结果")
            pair = sample["value"]
            if not isinstance(pair, list) or len(pair) != 2 or isinstance(pair[1], bool):
                raise ValueError("采样点格式异常")
            value = float(pair[1])
        except (KeyError, TypeError, IndexError, OverflowError) as exc:
            raise ValueError("向量格式异常") from exc
        found[names] = value if math.isfinite(value) and value >= 0 else None
    return found


def ratio(numerator, denominator, scale=1):
    if numerator is None or denominator is None or denominator <= 0:
        return None
    result = numerator / denominator * scale
    return result if math.isfinite(result) else None


def usage(values, seconds):
    row = {k: values.get(k) for k in USAGE}
    prompt, output = row["input_tokens"], row["output_tokens"]
    row["total_tokens"] = prompt + output if prompt is not None and output is not None else None
    row["requests_per_second"] = ratio(row["requests"], seconds)
    row["input_tokens_per_second"] = ratio(prompt, seconds)
    row["output_tokens_per_second"] = ratio(output, seconds)
    return row


def performance(values):
    # Weight latency by the observation count, never by the number of engines.
    row = {key + "_ms": ratio(values.get(key + "_sum"), values.get(key + "_count"), 1000)
           for key in LATENCY}
    tokens, requests = values.get("generation_sum"), values.get("generation_count")
    denominator = tokens - requests if tokens is not None and requests is not None else None
    row["tpot_ms"] = ratio(values.get("decode_sum"), denominator, 1000)
    for key in ("p95_ttft", "p95_e2e"):
        row[key + "_ms"] = ratio(values.get(key), 1, 1000)
    return row


def collect(monday, groups, labels, lookup, *, detailed, prefix):
    start = datetime.combine(monday, time.min, TZ)
    end = start + WEEK
    timestamp = int(end.timestamp())
    seconds = timestamp - int(start.timestamp())
    metrics = {**USAGE, **PERFORMANCE} if detailed else USAGE
    raw, issues = {}, []
    for key, metric in metrics.items():
        name = prefix + metric
        query = expression(name, groups, labels, seconds, timestamp)
        try:
            vector = parse_vector(lookup(query, timestamp), groups)
        except ValueError as exc:
            issues.append(f"{name} 查询异常，{exc}")
            continue
        if not vector:
            issues.append(f"{name} 无可计算样本")
        for names, value in vector.items():
            raw.setdefault(names, {})[key] = value

    models = []
    for names, values in raw.items():
        row = {"labels": dict(zip(groups, names)), **usage(values, seconds)}
        if detailed:
            row.update(performance(values))
        models.append(row)
    models.sort(key=lambda r: (r["requests"] is None, -(r["requests"] or 0), tuple(r["labels"].values())))

    sums = {}
    for key, metric in USAGE.items():
        values = [m[key] for m in models]
        sums[key] = math.fsum(values) if values and None not in values else None
        if any(v is not None for v in values) and None in values:
            issues.append(f"{prefix}{metric} 部分分组缺失，未计算相应合计")
        elif values and all(v is None for v in values) and not any(prefix + metric in i for i in issues):
            issues.append(f"{prefix}{metric} 没有有效数值")
    return {
        "start": monday.isoformat(), "end_inclusive": (monday + WEEK - timedelta(days=1)).isoformat(),
        "end_exclusive": end.isoformat(), "totals": usage(sums, seconds),
        "models": models, "issues": issues,
    }


def report(monday, groups, labels, lookup, *, prefix="vllm:", demo=False, compare=True):
    current = collect(monday, groups, labels, lookup, detailed=True, prefix=prefix)
    previous = None
    if compare and current["models"]:
        previous = collect(monday - WEEK, groups, labels, lookup, detailed=False, prefix=prefix)
    return {
        "demo": demo, "timezone": TZ.key, "group_by": groups, "labels": labels, "metric_prefix": prefix,
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "current": current, "previous": previous,
    }


def number(value, decimals=0):
    return "—" if value is None else f"{value:,.{decimals}f}"


def change(value, baseline):
    if value is None or not baseline:
        return "—"
    return f"{value / baseline - 1:+.1%}" if value != baseline else "持平"


def model_name(row):
    labels = row["labels"]
    extra = [f"{key}={val or '未标注'}" for key, val in labels.items() if key != "model_name"]
    return " · ".join([labels["model_name"], *extra])


def overview(data):
    previous = data["previous"]
    for key, label in (("requests", "结束请求"), ("input_tokens", "输入 Token"),
                       ("output_tokens", "输出 Token"), ("total_tokens", "总 Token")):
        value = data["current"]["totals"][key]
        delta = change(value, previous["totals"][key]) if previous else None
        yield label, number(value), delta


def tables(data):
    rows = data["current"]["models"]
    if not rows:
        return
    previous = data["previous"]
    prior = {tuple(r["labels"].values()): r for r in previous["models"]} if previous else {}
    headers = ["模型", "结束请求", "输入 Token", "输出 Token", "总 Token"]
    if previous:
        headers.extend(["请求环比", "Token 环比"])
    usage_rows = []
    for row in rows:
        cells = [model_name(row)] + [number(row[key]) for key in (*USAGE, "total_tokens")]
        if previous:
            old = prior.get(tuple(row["labels"].values()), {})
            cells.extend(change(row[k], old.get(k)) for k in ("requests", "total_tokens"))
        usage_rows.append(cells)
    yield "各模型用量", headers, usage_rows
    latency = ("ttft_ms", "p95_ttft_ms", "e2e_ms", "p95_e2e_ms", "queue_ms", "itl_ms", "tpot_ms")
    yield "请求延迟（毫秒）", [
        "模型", "首 Token 均值", "首 Token P95", "端到端均值", "端到端 P95", "排队均值", "ITL", "TPOT",
    ], [[model_name(r), *(number(r[k], 2) for k in latency)] for r in rows]
    yield "全周平均吞吐率", ["模型", "请求/秒", "输入 Token/秒", "输出 Token/秒"], [
        [model_name(r), number(r["requests_per_second"], 5),
         number(r["input_tokens_per_second"], 3), number(r["output_tokens_per_second"], 3)] for r in rows
    ]


def issues(data):
    for label, week in (("统计周", data["current"]), ("对照周", data["previous"])):
        if week is None:
            continue
        if not week["models"]:
            yield f"{label}没有可用的模型数据，请检查时间范围、标签、指标前缀和数据保留时间。"
        for message in week["issues"]:
            yield f"{label} · {message}"


def notes(data):
    groups = "、".join(data["group_by"])
    filters = "、".join(f"{k}={v}" for k, v in data["labels"].items())
    yield f"按 {groups} 分组" + (f"，筛选 {filters}。" if filters else "，未附加标签筛选。")
    yield (f'结束请求使用 {data["metric_prefix"]}request_success_total。各序列先算周增量，再按组求和。'
           "展示值取整，多阶段或重复采集的部署可能重复计数。")
    yield "首 Token、端到端、排队和相邻 Token 间隔（ITL）按观测数加权。P95 从合并的直方图桶估算。"
    yield "TPOT 为解码总耗时除以扣除每次请求首个 Token 后的生成量。每秒吞吐率包含空闲时间。"
    if data["previous"]:
        old = data["previous"]
        yield f'环比基准为 {old["start"]} 至 {old["end_inclusive"]}。基准为零或缺少数据时显示 —。'
    yield f'缺少样本或分母无效时显示 —。生成时间为 {data["generated_at"]}。'


def markdown(data):
    week = data["current"]
    title = "TrafficReplay 模型使用周报" + ("（模拟数据）" if data["demo"] else "")
    lines = [f"# {title}", "", f'{week["start"]} 至 {week["end_inclusive"]} · 北京时间 · Prometheus', ""]
    escapes = {ord(ch): f"&#{ord(ch)};" for ch in "\\|\x60[]*_~"}

    def escape(text):
        return html.escape(text).translate(escapes)

    def table_row(cells):
        return "| " + " | ".join(escape(v) for v in cells) + " |"

    for label, value, delta in overview(data):
        lines.append(f"- {label} **{value}**" + (f"　环比 {delta}" if delta else ""))
    for heading, headers, rows in tables(data):
        lines.extend(["", f"## {heading}", "", table_row(headers),
                      table_row(["---"] + ["---:"] * (len(headers) - 1))])
        lines.extend(table_row(row) for row in rows)
    warnings = list(issues(data))
    if warnings:
        lines.extend(["", "## 数据提示", ""])
        lines.extend("- " + escape(text) for text in warnings)
    lines.extend(["", "## 统计说明", ""])
    lines.extend("- " + escape(text) for text in notes(data))
    return "\n".join(lines) + "\n"


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#eff3f6;color:#162d43;
font:15px/1.6 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{margin:30px auto;max-width:1120px;background:white;padding:36px 4%;border-top:5px solid #007766}
header,.top,.legend,.bar{display:flex;align-items:center;justify-content:space-between;gap:14px}
header{color:#006558;font-weight:700}h1{font-size:30px;margin:14px 0 0}
h2{font-size:18px;margin:28px 0 10px}p{margin:4px 0}small,footer,.legend{color:#526575;font-size:13px}
.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-top:24px}
.card{padding:14px;background:#eef6f5;color:#164c4a}.card strong{display:block;font-size:clamp(16px,2vw,24px);overflow-wrap:anywhere}
.scroll{overflow:auto}table{font-size:14px;border-collapse:collapse;width:100%}
th,td{text-align:right;white-space:nowrap;padding:9px;border-bottom:1px solid #dce4e9}
th{background:#eef2f6;color:#465c6c;font-weight:600}
th:first-child,td:first-child{text-align:left;white-space:normal;overflow-wrap:anywhere;min-width:125px;max-width:265px}
td:first-child{font-weight:600}.legend{justify-content:flex-end;flex-wrap:wrap;gap:10px}
.top h2{margin:0}.top{margin:26px 0 13px}.bar{font-size:14px;margin:12px 0}
.bar span{width:24%;overflow-wrap:anywhere}.bar b{width:16%;text-align:right;overflow-wrap:anywhere}
.track{display:flex;flex:1;background:#edf1f5;border-radius:3px;overflow:hidden}
i{display:block;height:13px;background:#087e72}i+i{background:#709ada}
.legend b:first-child{color:#087e72}.legend b+b{color:#4778b7}
aside{background:#fff6e6;color:#764a0a;padding:10px 16px;margin-top:20px;font-size:14px;overflow-wrap:anywhere}
footer{margin-top:24px;border-top:1px solid #dce4e9;overflow-wrap:anywhere}footer h2{font-size:15px}
@media(max-width:820px){main{margin:0;padding:20px 4%}.cards{grid-template-columns:repeat(2,minmax(0,1fr))}
h1{font-size:25px}.card{padding:10px}.top{align-items:flex-start;flex-direction:column;gap:2px}
.bar{gap:7px;font-size:12px}.bar span{width:30%}.bar b{width:26%}}
@media print{@page{margin:12mm}*{print-color-adjust:exact}body,main{margin:0;padding:0;background:white;font-size:11px}
h1{font-size:22px}h2{font-size:14px;margin:14px 0 6px;break-after:avoid}
.cards{grid-template-columns:repeat(4,minmax(0,1fr));margin-top:10px}.card strong{font-size:15px}
.scroll{overflow:visible}th,td{padding:4px}tr,.bar,.cards{break-inside:avoid}
table,small,footer,.bar,.legend{font-size:10px}.bar{margin:7px 0}.top{margin:15px 0 5px}}
"""


def html_report(data):
    week = data["current"]
    source = "模拟数据" if data["demo"] else "Prometheus · vLLM"
    parts = [f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TrafficReplay 模型使用周报 · {week["start"]} · {source}</title>
<style>{STYLE}</style>
<main><header><span>TrafficReplay</span><span>{source}</span></header>
<h1>模型使用周报</h1><small>{week["start"]} 至 {week["end_inclusive"]}　/　北京时间</small>
<div class="cards">"""]
    for label, value, delta in overview(data):
        comparison = f"<small>环比 {delta}</small>" if delta else ""
        parts.append(f'<div class="card">{label}<strong>{value}</strong>{comparison}</div>')
    parts.append("</div>")
    warnings = list(issues(data))
    if warnings:
        parts.append('<aside><b>数据提示</b>' + "".join(f"<p>{html.escape(s)}</p>" for s in warnings) + "</aside>")
    rows = [m for m in week["models"] if m["total_tokens"]]
    if rows:
        rows.sort(key=lambda m: m["total_tokens"], reverse=True)
        peak = rows[0]["total_tokens"]
        caption = "各模型 Token 用量" if len(rows) <= 8 else "Token 用量前 8 名"
        parts.append(f'<div class="top"><h2>{caption}</h2><div class="legend">'
                     '<b>■ 输入</b><b>■ 输出</b><span>右侧为总量</span></div></div>')
        for row in rows[:8]:
            inp, out = row["input_tokens"], row["output_tokens"]
            parts.append(f'<div class="bar"><span>{html.escape(model_name(row))}</span>'
                         f'<div class="track" title="输入 {number(inp)}，输出 {number(out)}">'
                         f'<i style="width:{inp / peak:.3%}"></i><i style="width:{out / peak:.3%}"></i>'
                         f'</div><b>{number(row["total_tokens"])}</b></div>')
    for heading, headers, rows in tables(data):
        parts.append(f'<section><h2>{heading}</h2><div class="scroll"><table><thead><tr>')
        parts.extend(f"<th>{name}</th>" for name in headers)
        parts.append("</tr></thead><tbody>")
        for row in rows:
            parts.append("<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in row) + "</tr>")
        parts.append("</tbody></table></div></section>")
    parts.append("<footer><h2>统计说明</h2>")
    parts.extend(f"<p>{html.escape(note)}</p>" for note in notes(data))
    parts.append("</footer></main></html>")
    return "\n".join(parts) + "\n"


def demo_lookup(monday, groups, labels, prefix):
    """Produce deterministic instant vectors, exercising the same parsing and calculations."""
    end = int(datetime.combine(monday + WEEK, time.min, TZ).timestamp())
    samples = [
        ("demo-chat", 182400, 950, 184, 0.225, 3.08, 0.84),
        ("demo-code", 81740, 2450, 460, 0.358, 8.51, 1.09),
        ("demo-reasoning", 43620, 1680, 1240, 0.476, 22.6, 0.90),
        ("demo-small", 33500, 382, 92, 0.087, 1.12, 1.21),
    ]

    def lookup(query, stamp):
        metric = query.split("increase(" + prefix, 1)[1].split("[", 1)[0].split("{", 1)[0]
        vector = []
        for model, n, prompt, output, ttft, e2e, factor in samples:
            names = {"model_name": model, "role": "proxy"}
            if any(names.get(k, v) != v for k, v in labels.items()):
                continue
            if stamp != end:
                n = round(n * factor)
            decode = e2e - ttft
            values = {
                "request_success_total": n, "prompt_tokens_total": prompt * n,
                "generation_tokens_total": output * n, "request_generation_tokens_sum": output * n,
                "request_generation_tokens_count": n, "request_decode_time_seconds_sum": decode * n,
            }
            for key, mean in (("ttft", ttft), ("e2e", e2e), ("queue", ttft / 5), ("itl", decode / (output-1))):
                count = n if key != "itl" else n * (output - 1)
                values[LATENCY[key] + "_sum"] = mean * count
                values[LATENCY[key] + "_count"] = count
                values[LATENCY[key] + "_bucket"] = mean * 2.1
            tags = {k: names.get(k, labels.get(k, "demo")) for k in groups}
            vector.append({"metric": tags, "value": [stamp, str(values[metric])]})
        return vector

    return lookup


def write_report(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with tmp:
            tmp.write(text)
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", default=os.environ.get("PROMETHEUS_URL") or "http://127.0.0.1:9090",
                        help="Prometheus 基地址，默认 PROMETHEUS_URL 或 http://127.0.0.1:9090")
    source.add_argument("--demo", action="store_true", help="使用离线模拟数据")
    parser.add_argument("--query-path", default="/api/v1/query", help="看板代理可用 /api/prometheus/query")
    parser.add_argument("--week", type=date.fromisoformat, help="已结束自然周的周一 YYYY-MM-DD，默认上周")
    parser.add_argument("--no-compare", action="store_true", help="不查询前一周用量")
    parser.add_argument("--group-by", default="model_name", help="分组标签，例如 model_name,role")
    parser.add_argument("--label", action="append", default=[], metavar="KEY=VALUE", help="精确筛选，可重复")
    parser.add_argument("--metric-prefix", choices=("vllm:", "vllm_"), default="vllm:")
    parser.add_argument("--timeout", type=float, default=30, help="每次查询超时秒数，默认 30")
    parser.add_argument("--format", choices=("md", "html", "json"), help="默认按文件扩展名选择，终端默认 Markdown")
    parser.add_argument("-o", "--output", type=Path, help="输出路径，默认打印到终端")
    args = parser.parse_args()
    today = datetime.now(TZ).date()
    monday = args.week or today - timedelta(days=today.weekday() + 7)
    if monday.weekday() or monday > today - WEEK or monday < date(1970, 1, 12):
        parser.error("--week 须为已结束自然周的周一，例如 2026-12-14")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 须为正数")
    groups = tuple(k.strip() for k in args.group_by.split(","))
    try:
        labels = check_labels(groups, args.label)
        if args.demo:
            lookup = demo_lookup(monday, groups, labels, args.metric_prefix)
        else:
            lookup = make_client(args.url, args.query_path, args.timeout)
        data = report(monday, groups, labels, lookup, prefix=args.metric_prefix,
                      demo=args.demo, compare=not args.no_compare)
        suffix = args.output.suffix.lower() if args.output else ""
        fmt = args.format or {".json": "json", ".html": "html"}.get(suffix, "md")
        if fmt == "json":
            text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        else:
            text = html_report(data) if fmt == "html" else markdown(data)
        if args.output:
            write_report(args.output, text)
        else:
            sys.stdout.write(text)
        if any(data["current"]["totals"][k] is None for k in USAGE):
            print("统计周的用量指标不完整，详见周报中的数据提示。", file=sys.stderr)
            return 1
    except (OSError, QueryError, ValueError, OverflowError) as exc:
        parser.exit(2, f"无法生成周报：{exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
