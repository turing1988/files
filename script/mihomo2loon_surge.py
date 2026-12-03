#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mihomo(Clash.Meta / Stash) proxy-groups → Loon + Surge 策略组转换器

读取 mihomo YAML 配置的 proxy-groups / proxy-providers / proxies 三段,生成可直接
粘贴进 Loon 与 Surge 配置的策略组片段:

  Loon : [Remote Proxy] / [Remote Filter] / [Proxy Group]
  Surge: [Proxy Group]

主要字段映射
  mihomo                     Loon                        Surge
  -------------------------  -------------------------  --------------------------
  type select/url-test/...   select/url-test/...         select/url-test/...
  type load-balance/fallback load-balance/fallback       load-balance/fallback
  type relay                 (不支持,告警后降级)           (不支持,告警后降级)
  type smart(Stash 扩展)      (降级 url-test,告警)         smart(Surge 5+)
  filter(+exclude-filter)    [Remote Filter] NameRegex    policy-regex-filter
  include-all / use          订阅名([Remote Proxy] 别名)   policy-path / include-other-group
  url                        url =                       url=
  interval / tolerance       interval = / tolerance =    interval= / tolerance=
  icon                       img-url =                   icon-url=
  lazy/max-failed-times 等   (忽略)                      (忽略)

sub.store 订阅链接的 target= 参数会自动改写为目标客户端(Loon/Surge)。

用法:
  python3 mihomo2loon_surge.py -i Main.yaml                       # 仅检查 proxy-groups 格式
  python3 mihomo2loon_surge.py -i Main.yaml --loon                # 输出 Loon 片段
  python3 mihomo2loon_surge.py -i Main.yaml --surge               # 输出 Surge 片段
  python3 mihomo2loon_surge.py -i Main.yaml --surge --surge-type auto
  python3 mihomo2loon_surge.py -i Main.yaml --surge --surge-extra 'evaluate-before-use=true'

说明:
  --surge-style、--surge-type 与 --surge-extra 仅在指定 --surge 时有效;
  Surge 组类型默认统一为 smart(显式 select 组除外),auto 为按 mihomo 原类型映射,
  smart 组不输出 url/interval/tolerance 等固定测速参数;
  url-test 组的 interval 固定为 300 秒(--urltest-interval 可调),覆盖 mihomo 源值。
"""

import argparse
import re
import sys
from datetime import datetime

try:
    import yaml
except ImportError:
    sys.exit("缺少 PyYAML,请先执行: pip3 install pyyaml")

# mihomo 组类型 → (Loon 类型, Surge 类型);None 表示目标端无对应
TYPE_MAP = {
    "select":       ("select", "select"),
    "url-test":     ("url-test", "url-test"),
    "fallback":     ("fallback", "fallback"),
    "load-balance": ("load-balance", "load-balance"),
    "relay":        (None, None),
    "smart":        ("url-test", "smart"),  # smart 为 Stash / Surge 5+ 专有
}

# mihomo 组的已知字段(其余字段出现时告警)
KNOWN_KEYS = {
    "name", "type", "proxies", "use",
    "include-all", "include-all-proxies", "include-all-providers",
    "filter", "exclude-filter", "url", "interval", "tolerance",
    "lazy", "icon", "timeout", "max-failed-times",
    "expected-status", "disable-udp", "hidden", "strategy",
}

# 两端均不支持、需告警的 mihomo 内置策略
UNSUPPORTED_BUILTIN = {"REJECT-DROP", "PASS", "COMPATIBLE"}


def is_substore(url):
    return bool(re.search(r"sub\.store/", url or ""))


def retarget_url(url, target):
    """把 sub.store 订阅链接的 target= 参数改写为目标客户端;其余原样返回"""
    if not url:
        return url
    if "target=" in url:
        return re.sub(r"([?&])target=[^&]*",
                      lambda m: m.group(1) + "target=" + target, url)
    if is_substore(url):
        return url + ("&" if "?" in url else "?") + "target=" + target
    return url


def combine_filter(include, exclude):
    """mihomo 的 filter + exclude-filter 合成单个正则(保持 search 匹配语义)"""
    if not exclude:
        return include
    if not include:
        return "(?!.*(?:{}))".format(exclude)
    return "(?=.*(?:{}))(?!.*(?:{}))".format(include, exclude)


def quote_surge_value(v):
    """Surge 行参数值中含逗号/引号/空格时用双引号包裹"""
    if any(c in v for c in '," '):
        return '"' + v.replace('"', '\\"') + '"'
    return v


def check_group_proxies(members, group_name, warnings):
    """显式策略列表中的内置策略检查"""
    for m in members:
        if m in UNSUPPORTED_BUILTIN:
            warnings.append("组 '{}': 策略 '{}' 两端均不支持,已原样保留".format(group_name, m))


def check_unknown_keys(group, warnings):
    unknown = set(group.keys()) - KNOWN_KEYS
    if unknown:
        warnings.append("组 '{}': 未识别字段 {},已忽略".format(
            group.get("name"), sorted(unknown)))


# ---------------------------------------------------------------- Loon ----

def convert_loon(groups, providers, local_proxies, opts, warnings):
    remote_proxy, remote_filter, proxy_group = [], [], []
    used_names = set(providers.keys())  # 组名/过滤器名/订阅名共用一个命名空间
    filter_cache = {}                   # 已生成的正则 → 过滤器名(相同正则复用)

    for pname, pconf in providers.items():
        url = retarget_url(str(pconf.get("url", "")), "Loon")
        remote_proxy.append("{} = {},enabled=true".format(pname, url))
        if pconf.get("filter") or pconf.get("exclude-filter"):
            warnings.append("[Remote Proxy] {}: mihomo 订阅级 filter 无法映射到 "
                           "Loon 的 Remote Proxy,已忽略".format(pname))

    for g in groups:
        name = str(g.get("name", ""))
        if "," in name:
            warnings.append("组 '{}': 名称含半角逗号,Loon/Surge 行格式无法直接使用".format(name))
        mtype = str(g.get("type", ""))
        if mtype == "smart":
            warnings.append("组 '{}': Loon 不支持 smart,已用 url-test 近似".format(name))
        loon_type = TYPE_MAP.get(mtype, (None, None))[0]
        if loon_type is None:
            fallback = "select" if mtype == "relay" else "url-test"
            warnings.append("组 '{}': Loon 不支持类型 '{}',降级为 {}".format(
                name, mtype, fallback))
            loon_type = fallback
        used_names.add(name)

        # mihomo 中 filter 只作用于 use/include-all 引入的订阅节点
        uses_dynamic = bool(g.get("use") or g.get("include-all")
                            or g.get("include-all-providers"))
        raw_regex = combine_filter(g.get("filter"), g.get("exclude-filter"))
        regex = None
        if raw_regex and not uses_dynamic:
            warnings.append("组 '{}': filter 无 use/include-all 来源,在 mihomo 中本就不生效,已忽略".format(name))
        elif raw_regex:
            regex = raw_regex

        members = [str(p) for p in (g.get("proxies") or [])]
        check_group_proxies(members, name, warnings)

        if g.get("include-all") or g.get("include-all-providers"):
            src_providers = list(providers)
        else:
            src_providers = [str(u) for u in (g.get("use") or [])]
        for u in src_providers:
            if u not in providers:
                warnings.append("组 '{}': 引用的订阅 '{}' 在 proxy-providers 中不存在".format(name, u))

        if regex:
            # NameRegex 过滤器本身作用于全部订阅节点与本地节点,
            # 不能再并列引用订阅名,否则未过滤的节点会被整组带入
            fname = filter_cache.get(regex)
            if fname is None:
                base = "{}_F".format(name)
                fname, n = base, 2
                while fname in used_names:
                    fname = "{}{}".format(base, n)
                    n += 1
                used_names.add(fname)
                filter_cache[regex] = fname
                if '"' in regex:
                    warnings.append("过滤器 {}: 正则含双引号,可能无法被 Loon 正确解析".format(fname))
                remote_filter.append('{} = NameRegex, FilterKey = "{}"'.format(fname, regex))
            members.append(fname)
        else:
            members += [p for p in src_providers if p not in members]

        # include-all/include-all-proxies 同时包含本地节点;
        # 有过滤器时 NameRegex 已覆盖本地节点,无需重复列出
        if (g.get("include-all") or g.get("include-all-proxies")) and not regex:
            members += [p for p in local_proxies if p not in members]

        if not members:
            warnings.append("组 '{}': 没有任何成员(缺 proxies/use/include-all)".format(name))

        params = []
        if g.get("url"):
            params.append("url = {}".format(g["url"]))
        if loon_type == "url-test":
            params.append("interval = {}".format(opts.urltest_interval))
        elif g.get("interval") is not None:
            params.append("interval = {}".format(g["interval"]))
        if g.get("tolerance") is not None:
            params.append("tolerance = {}".format(g["tolerance"]))
        if g.get("icon"):
            params.append("img-url = {}".format(g["icon"]))

        proxy_group.append(",".join(["{} = {}".format(name, loon_type)] + members + params))

    return remote_proxy, remote_filter, proxy_group


# ---------------------------------------------------------------- Surge ----

def convert_surge(groups, providers, local_proxies, opts, warnings):
    lines = []
    provider_items = list(providers.items())

    provider_url, provider_interval = "", None
    if provider_items:
        pname, pconf = provider_items[0]
        raw_url = str(pconf.get("url", ""))
        provider_url = retarget_url(raw_url, "Surge")
        provider_interval = pconf.get("interval")
        if raw_url and not is_substore(raw_url):
            warnings.append("订阅 '{}' 的 URL 非 sub.store,未改写 target 参数,"
                            "请确认其输出格式为 Surge 可用".format(pname))
        if len(provider_items) > 1:
            warnings.append("Surge 单个策略组仅支持一个 policy-path,已使用第一个订阅,其余忽略: "
                            + ", ".join(p for p, _ in provider_items[1:]))

    # shared 风格: 第一个含 use/include-all 的组作为"根组"携带订阅,其余组引用它
    root = None
    if (opts.surge_style or "shared") == "shared":
        for g in groups:
            if g.get("use") or g.get("include-all"):
                root = str(g.get("name", ""))
                break

    for g in groups:
        name = str(g.get("name", ""))
        mtype = str(g.get("type", ""))
        stype = TYPE_MAP.get(mtype, (None, None))[1]
        if stype is None:
            fallback = "select" if mtype == "relay" else "url-test"
            warnings.append("组 '{}': Surge 不支持类型 '{}',降级为 {}".format(name, mtype, fallback))
            stype = fallback
        if (opts.surge_type or "smart") != "auto" and mtype != "select":
            stype = opts.surge_type or "smart"

        parts = [stype] + [str(p) for p in (g.get("proxies") or [])]
        check_group_proxies(parts[1:], name, warnings)

        params = []
        uses_dynamic = bool(g.get("use") or g.get("include-all")
                            or g.get("include-all-providers") or g.get("include-all-proxies"))
        raw_regex = combine_filter(g.get("filter"), g.get("exclude-filter"))
        regex = None
        if raw_regex and not uses_dynamic:
            warnings.append("组 '{}': filter 无 use/include-all 来源,在 mihomo 中本就不生效,已忽略".format(name))
        elif raw_regex:
            regex = raw_regex
        if regex:
            params.append("policy-regex-filter=" + quote_surge_value(regex))

        if uses_dynamic:
            if root and name != root:
                # shared 非根组: 经根组继承订阅节点
                params.append("include-other-group={}".format(root))
                if g.get("include-all") and local_proxies:
                    params.append("include-all-proxies=1")
            else:
                if provider_url:
                    params.append("policy-path={}".format(provider_url))
                    if provider_interval is not None:
                        params.append("update-interval={}".format(provider_interval))
                if g.get("include-all") and local_proxies:
                    params.append("include-all-proxies=1")

        # smart 组由算法自选节点,不使用固定测速参数(与现有 Surge 配置风格一致)
        if stype != "smart":
            if g.get("url"):
                params.append("url={}".format(g["url"]))
            if stype == "url-test":
                params.append("interval={}".format(opts.urltest_interval))
            elif g.get("interval") is not None:
                params.append("interval={}".format(g["interval"]))
            if g.get("tolerance") is not None:
                params.append("tolerance={}".format(g["tolerance"]))
            if g.get("timeout") is not None:
                params.append("timeout={}".format(g["timeout"]))
        if g.get("icon"):
            params.append("icon-url={}".format(g["icon"]))
        params.extend(opts.surge_extra)

        lines.append("{} = ".format(name) + ", ".join(parts + params))

    return lines


# ---------------------------------------------------------------- 校验 ----

MIHOMO_GROUP_TYPES = {"select", "url-test", "fallback", "load-balance", "relay", "smart"}
BUILTIN_POLICIES = {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"}


def validate_groups(groups, providers, local_proxies):
    """校验 mihomo proxy-groups 的结构,返回 (errors, warnings)"""
    errors, warnings = [], []
    group_names = {str(g.get("name")) for g in groups if isinstance(g, dict)}
    name_counts = {}
    for g in groups:
        if isinstance(g, dict):
            name_counts[g.get("name")] = name_counts.get(g.get("name"), 0) + 1

    for i, g in enumerate(groups, 1):
        if not isinstance(g, dict):
            errors.append("第 {} 项不是字典".format(i))
            continue
        name = str(g.get("name") or "")
        if not name:
            errors.append("第 {} 项缺少 name".format(i))
            name = "#{}".format(i)
        if "," in name:
            errors.append("组 '{}': 名称含半角逗号".format(name))
        if name_counts.get(g.get("name"), 0) > 1:
            errors.append("组 '{}': 名称重复".format(name))

        mtype = str(g.get("type") or "")
        if not mtype:
            errors.append("组 '{}': 缺少 type".format(name))
        elif mtype not in MIHOMO_GROUP_TYPES:
            warnings.append("组 '{}': 类型 '{}' 可能不被 mihomo 核心支持".format(name, mtype))

        if not (g.get("proxies") or g.get("use") or g.get("include-all")
                or g.get("include-all-proxies") or g.get("include-all-providers")):
            errors.append("组 '{}': 无成员来源(需 proxies/use/include-all 之一)".format(name))

        for key in ("filter", "exclude-filter"):
            pat = g.get(key)
            if pat is None:
                continue
            if not isinstance(pat, str):
                errors.append("组 '{}': {} 不是字符串".format(name, key))
                continue
            try:
                re.compile(pat)
            except re.error as e:
                errors.append("组 '{}': {} 正则无效: {}".format(name, key, e))

        for u in (g.get("use") or []):
            if u not in providers:
                errors.append("组 '{}': use 引用的订阅 '{}' 不存在".format(name, u))

        for p in (g.get("proxies") or []):
            p = str(p)
            if p in BUILTIN_POLICIES or p in group_names or p in local_proxies:
                continue
            warnings.append("组 '{}': 策略 '{}' 未在配置中定义"
                            "(可能是订阅节点,无法静态校验)".format(name, p))

        for key in ("interval", "tolerance", "timeout"):
            v = g.get(key)
            if v is not None and not isinstance(v, (int, float)):
                errors.append("组 '{}': {} 应为数值,当前为 {!r}".format(name, key, v))

    return errors, warnings


# ---------------------------------------------------------------- 渲染 ----

def render_loon(remote_proxy, remote_filter, proxy_group):
    head = [
        "# 由 mihomo2loon_surge.py 生成于 {}".format(datetime.now().strftime("%Y-%m-%d %H:%M")),
        "# 用法: 三段分别替换/合并进 Loon 配置;[Remote Proxy] 中同名订阅已存在时保留原条目即可",
        "",
    ]
    out = list(head)
    for section, rows in (("[Remote Proxy]", remote_proxy),
                          ("[Remote Filter]", remote_filter),
                          ("[Proxy Group]", proxy_group)):
        if rows:
            out += [section] + rows + [""]
    return "\n".join(out).rstrip() + "\n"


def render_surge(proxy_group):
    return "\n".join([
        "# 由 mihomo2loon_surge.py 生成于 {}".format(datetime.now().strftime("%Y-%m-%d %H:%M")),
        "# 用法: 整段替换 Surge 配置的 [Proxy Group] 段",
        "",
        "[Proxy Group]",
        *proxy_group,
    ]) + "\n"


# argparse 界面文本中文化(usage/options 标题)
_ARGPARSE_ZH = {"usage: ": "用法: ", "options": "参数"}
argparse._ = lambda s: _ARGPARSE_ZH.get(s, s)


class _SurgeSubFormatter(argparse.HelpFormatter):
    """--surge-style/--surge-type/--surge-extra 在 --surge 之下缩进显示"""

    SUB_DESTS = ("surge_style", "surge_type", "surge_extra")

    def __init__(self, prog, **kwargs):
        # 加宽帮助列,给缩进后的子参数留出行内空间
        kwargs.setdefault("max_help_position", 27)
        super().__init__(prog, **kwargs)

    def _format_action_invocation(self, action):
        text = super()._format_action_invocation(action)
        if action.dest in self.SUB_DESTS:
            return "  " + text
        return text


def main():
    ap = argparse.ArgumentParser(
        description="将 mihomo 的 proxy-groups 转换为 Loon 与 Surge 策略组格式",
        add_help=False, formatter_class=_SurgeSubFormatter)
    ap.add_argument("-h", "--help", action="help",
                    help="显示此帮助信息并退出")
    ap.add_argument("-i", "--input", required=True,
                    help="mihomo YAML 配置路径")
    ap.add_argument("--loon", action="store_true",
                    help="只输出 Loon 配置片段到标准输出")
    ap.add_argument("--surge", action="store_true",
                    help="只输出 Surge 配置片段到标准输出")
    ap.add_argument("--surge-style", choices=["shared", "faithful"], default=None,
                    metavar="STYLE",
                    help="Surge 组节点来源: shared(默认)首组带订阅、其余组引用之;"
                         " faithful 每组自带订阅;仅在指定 --surge 时有效")
    ap.add_argument("--surge-type", choices=["auto", "select", "url-test", "fallback",
                                             "load-balance", "smart"], default=None,
                    metavar="TYPE",
                    help="Surge 组类型,默认 smart;auto 为按 mihomo 原类型;"
                         "仅在指定 --surge 时有效")
    ap.add_argument("--surge-extra", default="", metavar="KV",
                    help="追加到每个 Surge 组的参数,如 evaluate-before-use=true;"
                         "仅在指定 --surge 时有效")
    ap.add_argument("--urltest-interval", type=int, default=300, metavar="N",
                    help="url-test 组测速间隔秒数,默认 300")
    opts = ap.parse_args()
    if opts.loon and opts.surge:
        ap.error("--loon 与 --surge 不能同时指定")
    if not opts.surge and (opts.surge_style or opts.surge_type or opts.surge_extra):
        ap.error("--surge-style/--surge-type/--surge-extra 仅在指定 --surge 时有效")
    opts.surge_extra = [s.strip() for s in opts.surge_extra.split(",") if s.strip()]

    try:
        with open(opts.input, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        sys.exit("错误: 文件不存在: {}".format(opts.input))
    except OSError as e:
        sys.exit("错误: 无法读取 {}: {}".format(opts.input, e))
    except yaml.YAMLError as e:
        sys.exit("错误: YAML 解析失败: {}".format(e))

    groups = cfg.get("proxy-groups") or []
    providers = cfg.get("proxy-providers") or {}
    local_proxies = []
    if isinstance(cfg.get("proxies"), list):
        local_proxies = [str(p["name"]) for p in cfg["proxies"]
                         if isinstance(p, dict) and "name" in p]

    if not groups:
        sys.exit("输入文件中没有 proxy-groups,无需转换")

    # 基础格式校验(检查模式的核心,转换模式下作为前置门槛)
    errors, vwarns = validate_groups(groups, providers, local_proxies)
    convert_mode = opts.loon or opts.surge
    report_stream = sys.stderr if convert_mode else sys.stdout
    for w in vwarns:
        print("警告: " + w, file=report_stream)
    if errors:
        for e in errors:
            print("错误: " + e, file=report_stream)
        sys.exit(1)
    if not convert_mode:
        print("检查通过: {} 个策略组, {} 条警告".format(len(groups), len(vwarns)))
        return

    warnings = []
    for g in groups:
        check_unknown_keys(g, warnings)

    if opts.loon:
        print(render_loon(*convert_loon(groups, providers, local_proxies, opts, warnings)), end="")
    else:
        print(render_surge(convert_surge(groups, providers, local_proxies, opts, warnings)), end="")

    if warnings:
        warnings = list(dict.fromkeys(warnings))  # 去重,保持顺序
        print("\n" + "=" * 20, "警告 ({} 条)".format(len(warnings)), "=" * 20, file=sys.stderr)
        for w in warnings:
            print("  - " + w, file=sys.stderr)


if __name__ == "__main__":
    main()
