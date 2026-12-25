# TrafficReplay 模型周报

[weekly_report.py](weekly_report.py) 从 Prometheus 读取 vLLM 指标，按模型汇总请求量、输入与输出 Token、吞吐和延迟。默认统计北京时间上一个完整自然周，从周一零点到下周一零点，并与前一周对比用量。

## 生成周报

在仓库根目录运行。需要 Python 3.9 及以上版本和系统时区数据，仅使用标准库。

```bash
# 离线预览，使用模拟数据
python3 scripts/weekly_report.py --demo -o reports/demo.html

# 直连 Prometheus，生成上周的 HTML 周报
python3 scripts/weekly_report.py --url http://127.0.0.1:9090 -o reports/weekly.html

# 通过看板代理查询指定周，筛选部署并按模型和角色分组
python3 scripts/weekly_report.py --url https://dashboard.example.com \
  --query-path /api/prometheus/query --week 2026-12-14 \
  --label namespace=prod --label job=vllm --group-by model_name,role \
  -o reports/2026-12-14.json
```

- `--url` 填服务基地址，默认读取 `PROMETHEUS_URL`，未设置时使用 `http://127.0.0.1:9090`。默认查询路径为 `/api/v1/query`。需要认证时通过环境变量 `PROMETHEUS_BEARER_TOKEN` 或 `PROMETHEUS_TOKEN` 提供令牌，仅允许 HTTPS 或本机回环地址。
- `--week` 填已结束自然周的周一，格式为 `YYYY-MM-DD`。脚本仅发送 GET 请求，统计周查询 16 次，对照周另查 3 次。用 `--no-compare` 关闭环比，`--timeout` 设置单次超时秒数，默认 30 秒。
- 默认向终端输出 Markdown。`-o` 按文件后缀选择格式，也可用 `--format md|html|json` 指定。

如需定时更新，可在采用北京时间的服务器上参考以下 crontab 配置。它在每周一 08:00 查询本机 Prometheus 并更新同一份 HTML 文件。

```cron
0 8 * * 1 /usr/bin/python3 /opt/Lab-TrafficReplay/scripts/weekly_report.py --url http://127.0.0.1:9090 -o /opt/reports/weekly.html
```

## 指标口径

默认按 `model_name` 分组。下表省略 [vLLM 指标](https://docs.vllm.ai/en/latest/usage/metrics/)的前缀 `vllm:`，使用下划线命名的部署可加 `--metric-prefix vllm_`。各计数器先用 [Prometheus increase](https://prometheus.io/docs/prometheus/latest/querying/functions/#increase) 估算逐序列周增量，再按组求和。报告中的数量显示为整数，JSON 保留估算值。数据保留不足或采集中断时，已有样本不能证明整周覆盖完整。

| 周报指标 | 数据来源与计算方法 |
| --- | --- |
| 请求量、输入与输出 Token | 分别取 `request_success_total`、`prompt_tokens_total`、`generation_tokens_total` 的周增量。请求量按 vLLM 记录的结束请求统计。 |
| 平均 QPS、输入与输出 Token/s | 各自的周增量除以整周秒数，包含空闲时段。 |
| 平均首 Token 延迟（TTFT）、端到端延迟（E2E）、Token 间隔（ITL）、排队耗时 | 分别用 `time_to_first_token_seconds`、`e2e_request_latency_seconds`、`inter_token_latency_seconds`、`request_queue_time_seconds` 的 `_sum` 周增量除以 `_count` 周增量，按样本数加权。 |
| 平均每个后续 Token 耗时（TPOT） | 用周增量计算 `request_decode_time_seconds_sum / (request_generation_tokens_sum - request_generation_tokens_count)`，扣除每个请求的首个 Token。 |
| TTFT、E2E 的 P95 | 按组和 `le` 合并 `_bucket` 周增量，用 `histogram_quantile(0.95, …)` 估算。所有延迟以毫秒展示。 |

多阶段部署中，代理和工作节点可能重复记录同一请求。可先用 `--group-by model_name,role` 分开检查，再用 `--label role=proxy` 等筛选实际需要的采集来源。按角色分组本身不会去重。

## 缺失数据与退出码

缺少样本或分母非正时显示 `—`，JSON 中为 `null`。缺少可选性能指标或对照周数据时仍会生成周报。统计周无数据或任一分组缺少请求量、输入或输出 Token 时，脚本保留报告和缺失说明，退出码为 `1`。连接或认证失败时返回 `2`，保留已有文件。
