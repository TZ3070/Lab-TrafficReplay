#!/usr/bin/env bash
# bash prometheus_export.sh [--to EMAIL | --no-mail] [--url URL] [--out DIR] [--hours 336]
# 用 BACKUP_MAIL_TO 设置通知邮箱，PROMETHEUS_BACKUP_DIR 设置保存目录。
# 目录默认 $HOME/backups/prometheus_data，通知仅发送备份结果。
# 需要 bash、curl、jq 1.6+、gzip。默认用 sendmail，也可配置 SMTP_HOST、
# SMTP_PORT (465 或 587)、MAIL_FROM、SMTP_USER、SMTP_PASSWORD。
# 备份原始指标样本供分析，非 Prometheus TSDB 全库快照。
# 默认采集全部 vllm: / vllm_ 指标和同一 Prometheus 的 LiteLLM 输入、输出 Token 计数。
set -euo pipefail
umask 077
url=${PROMETHEUS_URL:-http://127.0.0.1:9090}
out=${PROMETHEUS_BACKUP_DIR:-$HOME/backups/prometheus_data}
to=${BACKUP_MAIL_TO:-}
hours=336
chunk=600
end=$(date +%s)
query_path=/api/v1/query
default_selector='{__name__=~"vllm:.*|vllm_.*|litellm_input_tokens_metric_total|litellm_output_tokens_metric_total"}'
selector=
legacy_include=0
mail=1
while (( $# )); do
    case "$1" in
        --no-mail) mail=0; shift; continue ;;
        --include-litellm) legacy_include=1; shift; continue ;; # 兼容旧命令
        --url) url=$2 ;;
        --out) out=$2 ;;
        --to) to=$2 ;;
        --hours) hours=$2 ;;
        --chunk) chunk=$2 ;;
        --start) start=$2 ;;
        --end) end=$2 ;;
        --query-path) query_path=$2 ;;
        --selector) selector=$2 ;;
        -h|--help) head -n 8 "$0"; exit 0 ;;
        *) echo "未知参数 $1" >&2; exit 1 ;;
    esac
    shift 2
done

if (( mail )) && [[ -z $to ]]; then
    echo "请设置 BACKUP_MAIL_TO、指定 --to EMAIL 或使用 --no-mail 仅保存数据" >&2
    exit 1
fi

if [[ -z $selector ]]; then
    selector=$default_selector
elif (( legacy_include )); then
    echo "--selector 是自定义查询，不能同时使用 --include-litellm" >&2
    exit 1
fi

notify() {
    local from=${MAIL_FROM:-${SMTP_USER:-}} port=${SMTP_PORT:-465} scheme=smtps
    local -a transport
    if [[ -n ${SMTP_HOST:-} ]]; then
        [[ -n $from ]] || { echo "SMTP 需要 MAIL_FROM" >&2; return 1; }
        if [[ $port != 465 ]]; then scheme=smtp; fi
        transport=(curl -q -fsS --ssl-reqd --max-time 90 --url "$scheme://$SMTP_HOST:$port"
                   --mail-from "$from" --mail-rcpt "$to" --upload-file -)
        if [[ -n ${SMTP_USER:-} ]]; then
            [[ -n ${SMTP_PASSWORD:-} ]] || return 1
            local auth="$SMTP_USER:$SMTP_PASSWORD"
            [[ $auth != *$'\n'* && $auth != *$'\r'* ]] || return 1
            auth=${auth//\\/\\\\}
            auth=${auth//\"/\\\"}
            transport+=(--config /dev/fd/3)
        fi
    else
        transport=("${SENDMAIL:-/usr/sbin/sendmail}" -i -t)
    fi
    {
        printf 'To: %s\r\n' "$to"
        if [[ -n $from ]]; then printf 'From: %s\r\n' "$from"; fi
        printf 'Subject: Prometheus vLLM backup - %s\r\n' "$status"
        printf 'MIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: 8bit\r\n\r\n'
        printf '%s\n' "$body" | sed 's/$/'$'\r''/'
    } | "${transport[@]}" 3< <(if [[ -n ${auth:-} ]]; then printf 'user = "%s"\n' "$auth"; fi)
}

tmp=
writer_pid=
stage="检查配置和命令依赖"

cleanup() {
    # 仅清理本次任务的临时文件，保留已完成的备份和其他任务的文件。
    if [[ -n $writer_pid ]]; then
        kill -TERM "$writer_pid" 2>/dev/null || :
        wait "$writer_pid" 2>/dev/null || :
    fi
    if [[ -n $tmp ]] && ! rm -f -- "$tmp"; then
        echo "临时文件清理失败：$tmp" >&2
    fi
}

finish() {
    local rc=$?
    trap - EXIT
    trap '' HUP INT QUIT TERM
    set +e
    cleanup
    if (( rc != 0 )); then
        status=FAILED
        body="备份失败，未生成新备份
目录 $out
失败阶段 $stage
退出码 ${rc}，详情见服务器日志"
    fi
    printf '%s\n' "$body"
    if (( mail )); then
        if notify; then
            echo "已提交结果通知给 $to"
        else
            echo "结果邮件提交失败，请检查发信服务" >&2
            if (( rc == 0 )); then rc=2; fi
        fi
    fi
    exit "$rc"
}
trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 131' QUIT
trap 'exit 143' TERM
for cmd in curl gzip jq mktemp; do
    command -v "$cmd" >/dev/null || { echo "缺少 $cmd" >&2; exit 1; }
done
for value in "$hours" "$chunk" "$end" "${start:-1}"; do
    [[ $value =~ ^[1-9][0-9]*$ ]] || exit 1
done
start=${start:-$((end-hours*3600))}
(( start >= 0 && start < end )) || exit 1
token=${PROMETHEUS_TOKEN:-${PROMETHEUS_BEARER_TOKEN:-}}
if [[ -n $token ]]; then
    [[ $url =~ ^https:// || $url =~ ^http://(127\.0\.0\.1|localhost)(:[0-9]+)?(/|$) ]] || exit 1
    [[ $token != *$'\n'* && $token != *$'\r'* ]] || exit 1
fi
stage="创建备份目录或临时文件"
mkdir -p -- "$out"
tmp=$(mktemp "$out/.vllm.tmp.XXXXXXXX")
dest="$out/vllm_${start}_${end}_${tmp##*.}.jsonl.gz"

collect() {
    local left right
    for ((left=start; left<end; left+=chunk)); do
        [[ -f $tmp ]] || return 1
        right=$((left+chunk))
        if ((right>end)); then right=$end; fi
        curl -q -fsS --connect-timeout 10 --max-time 120 --get \
            -H @- --data-urlencode "query=$selector[$((right-left))s]" \
            --data-urlencode "time=$right" "${url%/}$query_path" \
            <<<"${token:+Authorization: Bearer $token}" |
        jq -ce --argjson l "$left" --argjson r "$right" --arg sel "$selector" '
          if .status!="success" or (.warnings|length)>0 or .data.resultType!="matrix"
             or (.data.result|type)!="array" then error("Prometheus 查询异常或含警告")
          else {start:$l,end:$r,selector:$sel,result:(.data.result | map(
            if has("values") then .values |= map(select(.[0]>$l and .[0]<=$r)) else . end |
            if has("histograms") then .histograms |= map(select(.[0]>$l and .[0]<=$r)) else . end
          ))} end' || { echo "查询失败 ($left, $right]" >&2; return 1; }
    done
}
stage="查询 Prometheus 或写入压缩文件"
# 用 wait 等待管道，使主脚本收到终止信号后无需等完整个 14 天的查询。
collect | gzip -c > "$tmp" &
writer_pid=$!
wait "$writer_pid"
writer_pid=
stage="解压校验、核对时间范围和样本数（无样本也视为失败）"
stats=$(gzip -dc "$tmp" | jq -ner --argjson start "$start" --argjson end "$end" --argjson step "$chunk" '
  reduce inputs as $x ({cursor:$start,total:0,empty:0,vllm:false,input:false,output:false};
    if $x.start!=.cursor or $x.end!=([.cursor+$step,$end]|min) then error("查询区间不连续") else . end |
    .total as $before |
    reduce $x.result[] as $row (.;
      (($row.values|length)+($row.histograms|length)) as $n |
      .total += $n |
      if $n > 0 and (.vllm and .input and .output | not) then
        ($row.metric.__name__ // "") as $name |
        if $name=="litellm_input_tokens_metric_total" then .input=true
        elif $name=="litellm_output_tokens_metric_total" then .output=true
        elif ($name|startswith("vllm:") or startswith("vllm_")) then .vllm=true
        else . end
      else . end) |
    .cursor=$x.end | if .total==$before then .empty+=1 else . end)
  | if .cursor!=$end or .total==0 then error("区间不完整或无样本")
    else [.total,.empty,.vllm,.input,.output]|@tsv end')
read -r total empty has_vllm has_input has_output <<< "$stats"
stage="校验后重命名压缩包"
size=$(wc -c < "$tmp")
status=SUCCESS
result="备份成功，压缩文件校验通过"
if (( empty > 0 )); then
    status=WARNING
    result="文件已保存，但有 $empty 个查询时段没有样本"
fi
if [[ $selector == "$default_selector" ]]; then
    missing=
    if [[ $has_vllm != true ]]; then missing+=" vLLM"; fi
    if [[ $has_input != true ]]; then missing+=" litellm_input_tokens_metric_total"; fi
    if [[ $has_output != true ]]; then missing+=" litellm_output_tokens_metric_total"; fi
    if [[ -n $missing ]]; then
        status=WARNING
        result="文件已保存，整个查询范围内未发现以下样本：${missing}。空时段数 $empty"
    fi
fi
body="$result
文件 $dest
时间范围（Unix 秒）($start, $end]
样本数 $total
大小 $size 字节"
# 同目录原子重命名，避免其他程序读到半成品或覆盖已有备份。
if [[ -e $dest || -L $dest ]] || ! mv -n -- "$tmp" "$dest" || [[ -e $tmp ]]; then
    echo "无法重命名为 $dest" >&2
    exit 1
fi
tmp=
