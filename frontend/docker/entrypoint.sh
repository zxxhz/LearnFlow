#!/bin/sh
# 生成静态公开首页 /usr/share/nginx/html/home/index.html
# 环境变量：SITE_ICP_NUMBER / SITE_ICP_URL / SITE_POLICE_NUMBER / SITE_POLICE_URL / SITE_SHOW_APP_ENTRY
# 可选：TRUSTED_HOST_PROXIES（宿主反代 IP/CIDR，逗号或空格分隔）声明前置可信代理链
set -eu

TEMPLATE="${LF_HOME_TEMPLATE:-/usr/share/nginx/html/home/home.template.html}"
OUTPUT="${LF_HOME_OUTPUT:-/usr/share/nginx/html/home/index.html}"

# 默认不信任任何宿主机转发头；仅当显式配置 TRUSTED_HOST_PROXIES 时启用 realip 并采信
# 宿主反代传入的 X-Forwarded-Proto。写入配置目录/片段文件供 nginx 启动加载。
write_proxy_trust_config() {
    conf_dir="${LF_NGINX_CONF_DIR:-/etc/nginx/conf.d}"
    snippet_dir="${LF_NGINX_SNIPPET_DIR:-/etc/nginx/snippets}"
    trusted="$(printf '%s' "${TRUSTED_HOST_PROXIES:-}" | tr ',' ' ')"
    geo_entries=""
    realip_lines=""
    for cidr in $trusted; do
        case "$cidr" in
            ""|*[!0-9a-fA-F:./]*) continue ;;
        esac
        geo_entries="${geo_entries}    ${cidr} 1;
"
        realip_lines="${realip_lines}set_real_ip_from ${cidr};
"
    done
    cat > "${conf_dir}/00-lf-proxy-trust.conf" <<EOF
geo \$realip_remote_addr \$lf_trusted_host_proxy {
    default 0;
${geo_entries}}
map \$http_x_forwarded_proto \$lf_incoming_proto {
    https https;
    default \$scheme;
}
map \$lf_trusted_host_proxy \$lf_forwarded_proto {
    1 \$lf_incoming_proto;
    default \$scheme;
}
EOF
    {
        printf '%s' "$realip_lines"
        if [ -n "$realip_lines" ]; then
            printf 'real_ip_header X-Forwarded-For;\nreal_ip_recursive on;\n'
        fi
    } > "${snippet_dir}/lf-realip.conf"
}

write_proxy_trust_config

html_escape() {
    printf '%s' "$1" | sed \
        -e 's/&/\&amp;/g' \
        -e 's/</\&lt;/g' \
        -e 's/>/\&gt;/g' \
        -e 's/"/\&quot;/g' \
        -e "s/'/\&#39;/g"
}

is_truthy() {
    case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

# 仅接受 http/https、无空白/控制字符、无认证信息的链接
valid_url() {
    case "$1" in
        http://*|https://*) ;;
        *) return 1 ;;
    esac
    case "$1" in
        *[[:space:]]*|*'"'*|*'<'*|*'>'*) return 1 ;;
    esac
    rest="${1#*://}"
    authority="${rest%%/*}"
    case "$authority" in
        ""|:*|*@*) return 1 ;;
    esac
    case "$rest" in
        *[[:cntrl:]]*) return 1 ;;
    esac
    return 0
}

make_filing_item() {
    number="$(printf '%s' "$1" | tr -d '\r\n')"
    url="$(printf '%s' "$2" | tr -d '\r\n')"
    [ -n "$number" ] || return 0
    safe_number="$(html_escape "$number")"
    if [ -n "$url" ] && valid_url "$url"; then
        safe_url="$(html_escape "$url")"
        printf '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' "$safe_url" "$safe_number"
    else
        printf '<span>%s</span>' "$safe_number"
    fi
}

APP_ENTRY=""
if is_truthy "${SITE_SHOW_APP_ENTRY:-}"; then
    APP_ENTRY='<a class="app-entry" href="/app/">进入学习 <span aria-hidden="true">→</span></a>'
fi

ICP_URL="${SITE_ICP_URL:-https://beian.miit.gov.cn/}"
POLICE_URL="${SITE_POLICE_URL:-https://beian.mps.gov.cn/}"
ICP_ITEM="$(make_filing_item "${SITE_ICP_NUMBER:-}" "$ICP_URL")"
POLICE_ITEM="$(make_filing_item "${SITE_POLICE_NUMBER:-}" "$POLICE_URL")"

FILING=""
if [ -n "$ICP_ITEM" ] || [ -n "$POLICE_ITEM" ]; then
    if [ -n "$ICP_ITEM" ] && [ -n "$POLICE_ITEM" ]; then
        FILING="<footer class=\"filing\">${ICP_ITEM}<span class=\"sep\">·</span>${POLICE_ITEM}</footer>"
    elif [ -n "$ICP_ITEM" ]; then
        FILING="<footer class=\"filing\">${ICP_ITEM}</footer>"
    else
        FILING="<footer class=\"filing\">${POLICE_ITEM}</footer>"
    fi
fi

TMP_FILE="${OUTPUT}.tmp"
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
        "@@LF_APP_ENTRY@@") printf '%s\n' "$APP_ENTRY" ;;
        "@@LF_FILING@@") printf '%s\n' "$FILING" ;;
        *) printf '%s\n' "$line" ;;
    esac
done < "$TEMPLATE" > "$TMP_FILE"
mv "$TMP_FILE" "$OUTPUT"
