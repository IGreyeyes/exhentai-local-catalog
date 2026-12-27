"""Local selection rules shared by the two collectors. No source requests here."""
import time


DAY = 86400
TARGETS = {"missing": "仅补缺失收藏数", "stale": "仅刷新过期读数", "failed": "仅重试失败项",
           "metadata": "仅补缺失资料", "sample": "收藏历史采样"}
DEFAULTS = dict(target="missing", days=30, failure="all", budget=100, hot=1000)


def options(raw, *, nh=False):
    if not isinstance(raw, dict) or raw.keys() - DEFAULTS.keys():
        raise ValueError("请重新选择智能采集条件。")
    result = {**DEFAULTS, **raw}
    failures = ("all", "network", "unavailable", "missing", "invalid") if nh else (
        "all", "network", "unavailable", "uncertain", "other")
    if (not isinstance(result["target"], str) or result["target"] not in TARGETS
            or result["failure"] not in failures):
        raise ValueError("请选择有效的采集目标和失败类型。")
    for key, limit, label in (("days", 3650, "过期天数"), ("budget", 100000, "每日采样请求预算"),
                              ("hot", 1000000000, "热门收藏数门槛")):
        if type(result[key]) is not int or not 1 <= result[key] <= limit:
            raise ValueError(f"{label}须为 1～{limit} 的整数。")
    return result


def today(now=None):
    return int(time.strftime("%Y%m%d", time.localtime(now)))


def sample_sql(policy, now, *, nh):
    """New and popular works daily, others weekly, unchanged for a month monthly."""
    stamp, amount, posted, key = (("d.checked_at", "d.favorites", "d.uploaded", "w.id") if nh else
                                  ("f.checked_at", "f.favorite_count", "g.posted", "g.gid"))
    recent = f"{posted} BETWEEN {now-7*DAY} AND {now}"
    hot = f"{amount}>={policy['hot']}"
    stable = f"""EXISTS (SELECT 1 FROM favorite_history h WHERE h.id={key}
        AND h.stamp<={now-30*DAY} AND h.amount={amount})
        AND NOT EXISTS (SELECT 1 FROM favorite_history h WHERE h.id={key}
        AND h.stamp>={now-30*DAY} AND h.amount<>{amount})"""
    eligible = f"""({amount} IS NULL OR ({stamp}>0 AND {stamp}<={now-DAY}
        AND ({recent} OR {hot} OR {stamp}<={now-30*DAY}
        OR ({stamp}<={now-7*DAY} AND NOT ({stable})))))"""
    order = f"""CASE WHEN {recent} THEN 0 WHEN {hot} THEN 1
        WHEN {amount} IS NULL THEN 2 ELSE 3 END, coalesce({stamp},0), {key} DESC"""
    return eligible, order


def ex_filter(policy, now, host, *, saved=False):
    alias = "t" if saved else "g"
    target = policy["target"]
    if target == "missing":
        return "f.gid IS NULL", ()
    if target == "stale":
        return "(f.checked_at IS NOT NULL AND f.checked_at>0 AND f.checked_at<?)", (now-policy["days"]*DAY,)
    if target == "metadata":
        return f"NOT EXISTS (SELECT 1 FROM rating_counts rc WHERE rc.gid={alias}.gid)", ()
    if target == "sample":
        # On resume the sample is already frozen. Skip any newer measurements.
        if saved:
            return "(f.checked_at IS NULL OR f.checked_at<=?)", (now-DAY,)
        return sample_sql(policy, now, nh=False)[0], ()
    # Before 1.7.7 failures have only a display message. Keep imported messages
    # intact and use the same categories for old and new records.
    condition = f"""failure.gid={alias}.gid AND failure.token={alias}.token AND failure.source=?
        AND (f.checked_at IS NULL OR f.checked_at<=failure.failed_at)"""
    if policy["failure"] == "all":
        return f"EXISTS (SELECT 1 FROM collection_failures failure WHERE {condition})", (host,)
    category = """CASE
        WHEN error LIKE '%已在浏览器确认%不可访问%' THEN 'unavailable'
        WHEN error LIKE '%未确认%' OR error LIKE '%尚不能确认%' OR error LIKE '%确认不可访问%'
            OR error LIKE '%not available%' OR error LIKE '%源站访问异常%' THEN 'uncertain'
        WHEN error LIKE '%网络%' OR error LIKE '%超时%' OR error LIKE '%连接%'
            OR error LIKE '%响应%' OR error LIKE '%HTTP 5%' OR error LIKE '%完整接收%'
            OR error LIKE '%network%' OR error LIKE '%timeout%' THEN 'network'
        WHEN error LIKE '%未找到%' OR error LIKE '%已移除%' OR error LIKE '%下架%'
            OR error LIKE '%作品访问失败%' OR error LIKE '%不可访问%' OR error LIKE '%unavailable%'
            OR error LIKE '%不可用%' OR error LIKE '%已删除%' OR error LIKE '%not found%'
            OR error LIKE '%HTTP 404%' OR error LIKE '%HTTP 410%' THEN 'unavailable'
        ELSE 'other' END"""
    return f"EXISTS (SELECT 1 FROM collection_failures failure WHERE {condition} AND ({category})=?)", (
        host, policy["failure"])


def nh_candidates(policy, now, *, ordered=True):
    """A frozen selection can include old eight-column archives with no detail rows."""
    join = "works w LEFT JOIN nh_details d ON d.id=w.id"
    available = "d.status IS NOT 'unavailable'"
    order = "(d.uploaded IS NULL) DESC, coalesce(d.checked_at,0), w.id DESC"
    target = policy["target"]
    args = ()
    if target == "missing":
        where = f"{available} AND d.favorites IS NULL"
    elif target == "stale":
        where = f"{available} AND d.favorites IS NOT NULL AND d.checked_at>0 AND d.checked_at<?"
        args = (now-policy["days"]*DAY,)
    elif target == "metadata":
        where = f"{available} AND d.uploaded IS NULL"
    elif target == "failed":
        join += " LEFT JOIN nh_issues issue ON issue.id=w.id"
        where = "(d.status='unavailable' OR issue.id IS NOT NULL)"
        if policy["failure"] != "all":
            where += " AND coalesce(issue.kind,'unavailable')=?"
            args = (policy["failure"],)
    else:
        eligible, order = sample_sql(policy, now, nh=True)
        where = f"{available} AND {eligible}"
    return "SELECT w.id FROM "+join+" WHERE "+where+(" ORDER BY "+order if ordered else ""), args
