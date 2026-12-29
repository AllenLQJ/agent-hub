"""Read-only batch timing and conservative comparisons of first-review outcomes."""
import json
import math
import re
import time
from collections import Counter, defaultdict

from .deliver import model_family
from .models import HubError, TERMINAL, redact
from .review_queue import effective_limits

WINDOW_DAYS = 90
MIN_REVIEWS = 5
MIN_BATCHES = 3
MAX_MODELS = 24
REASONS = {
    'no_category': '本批次未指定类别，未比较其他工作项',
    'insufficient_data': '至少需要两种模型各有 5 次有效首审、来自至少 3 批，单批占比不超过一半，有效覆盖率至少 80%',
    'inconclusive': '首审通过率的 95% Wilson 区间有重叠，暂不推荐',
    'too_many_models': '候选模型过多，仅展示部分统计，暂不推荐',
    'recommended': '首审通过率区间分离。派发前仍须核实能力、额度和审核独立性',
}


def _wilson(passed, total):
    """Wilson score interval for a binomial proportion, used as a conservative display gate."""
    z = 1.959963984540054
    p = passed / total
    scale = 1 + z * z / total
    center = (p + z * z / (2 * total)) / scale
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / scale
    return max(0, center - half), min(1, center + half)


def _family(model):
    # No executor-name or quota-pool fallback for historical observations.
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', model):
        return None
    if redact(model) != model:
        return None
    return model_family(model, {})


def _history(db, wid, category, now):
    # Pin the population by original work_item_id, never a link added after execution.
    # Read only compact task metadata. Even purged prompts and result files are unnecessary.
    return db.execute("""
        SELECT t.id, w.id AS batch, t.state, t.created, t.updated,
               json_extract(t.data,'$.work_relation') AS role,
               json_extract(t.data,'$.work_related_task_id') AS subject,
               json_extract(t.data,'$.model') AS model,
               json_extract(t.data,'$.result.review_decision') AS decision,
               t.workspace_quarantined OR COALESCE(json_extract(t.data,'$.merge_blocked'),0)
                 OR COALESCE(json_extract(t.data,'$.ref_integrity.merge_blocked'),0) AS blocked
        FROM work_items w JOIN tasks t ON json_extract(t.data,'$.work_item_id') = w.id
        WHERE w.id != ? AND json_extract(w.data,'$.batch_policy.category') = ?
          AND t.created BETWEEN ? AND ?
          AND json_extract(t.data,'$.parent_id') IS NULL
          AND json_extract(t.data,'$.reviewed_task_id') IS NULL
          AND ((json_extract(t.data,'$.work_relation')='development'
                AND json_extract(t.data,'$.mode')='edit_worktree')
            OR (json_extract(t.data,'$.work_relation')='review'
                AND json_extract(t.data,'$.mode')='read_only'
                AND json_extract(t.data,'$.work_related_task_id') IS NOT NULL))
        ORDER BY t.created, t.id""", (wid, category, now - WINDOW_DAYS * 86400, now))


def _outcome(dev, review, now):
    if dev['state'] != 'succeeded':
        return 'execution_failed'
    if dev['blocked'] or not dev['created'] <= dev['updated'] <= now:
        return 'invalid'
    if review is None:
        return 'unreviewed'
    family = _family(review['model'])
    if (not family or family == _family(dev['model']) or review['blocked']
            or review['state'] != 'succeeded' or review['decision'] not in ('PASS', 'FAIL')
            or not dev['updated'] < review['created'] <= review['updated'] <= now):
        return 'invalid'
    return 'passed' if review['decision'] == 'PASS' else 'rejected'


def _group(model, counts, batches):
    n = counts['passed'] + counts['rejected']
    total = sum(counts.values())
    issues = []
    if n < MIN_REVIEWS:
        issues.append('few_reviews')
    if len(batches) < MIN_BATCHES:
        issues.append('few_batches')
    if max(batches.values(), default=0) * 2 > n:
        issues.append('concentrated')
    if n * 5 < total * 4:
        issues.append('low_coverage')
    return dict(model=model, samples=n, batches=len(batches), passed=counts['passed'], rejected=counts['rejected'],
                execution_failed=counts['execution_failed'], unreviewed=counts['unreviewed'], invalid=counts['invalid'],
                coverage=n / total, pass_rate=counts['passed'] / n if n else None,
                interval_95=list(_wilson(counts['passed'], n)) if n else None, exclusions=issues)


def compare_models(db, wid, category, models, now):
    report = dict(window_days=WINDOW_DAYS, category=redact(category) if category else None,
                  recommended_model=None, models=[], unclassified=0)

    def finish(status):
        return dict(report, status=status, reason=REASONS[status])

    if not category:
        return finish('no_category')
    configured = {m for m in models if _family(m)}
    counts, batches = defaultdict(Counter), defaultdict(Counter)
    devs, first = [], {}
    for row in _history(db, wid, category, now):
        if row['role'] == 'review':
            # The first attempt stays first even when it failed or had no valid verdict.
            first.setdefault((row['batch'], row['subject']), row)
        elif row['state'] in TERMINAL:
            if row['model'] in configured:
                devs.append(row)
            else:
                report['unclassified'] += 1
    for dev in devs:
        model = dev['model']
        result = _outcome(dev, first.get((dev['batch'], dev['id'])), now)
        counts[model][result] += 1
        if result in ('passed', 'rejected'):
            batches[model][dev['batch']] += 1
    groups = [_group(m, counts[m], batches[m]) for m in sorted(counts)]
    report['models'] = groups[:MAX_MODELS]
    if len(groups) > MAX_MODELS:
        return finish('too_many_models')
    eligible = sorted((g for g in groups if not g['exclusions']), key=lambda g: -g['pass_rate'])
    if len(eligible) < 2:
        return finish('insufficient_data')
    best = eligible[0]
    if best['interval_95'][0] <= max(g['interval_95'][1] for g in eligible[1:]):
        return finish('inconclusive')
    report['recommended_model'] = best['model']
    return finish('recommended')


def batch_report(service, work_item_id):
    from .batch_timing import measure
    if not isinstance(work_item_id, str) or not work_item_id.strip() or len(work_item_id) > 200:
        raise HubError('INVALID_ARGUMENT', '需要有效工作项 ID')
    # Current configuration is an eligibility filter only. Never diagnose, refresh quota, or switch.
    models = [getattr(a, 'model', None) for a in service.adapters.values()
              if 'edit_worktree' in getattr(a, 'capabilities', ())]
    with service.store.connection() as db:
        db.execute('BEGIN')
        row = db.execute('SELECT data FROM work_items WHERE id=?', (work_item_id,)).fetchone()
        if not row:
            raise HubError('WORK_ITEM_NOT_FOUND', '工作项不存在')
        policy = json.loads(row[0]).get('batch_policy', {})
        now = time.time()
        timing = measure(db, work_item_id)
        advice = compare_models(db, work_item_id, policy.get('category'), models, now)
    if 'category' in policy:
        policy['category'] = advice['category']
    return dict(contract_version='1.0', work_item_id=work_item_id, as_of=now, batch_policy=policy,
                effective_limits=effective_limits(policy, service.concurrency, service.review_limits['max_pending']),
                timing=timing, advice=advice)


def render_report(report):
    t, a, limits = report['timing'], report['advice'], report['effective_limits']
    elapsed = t['elapsed_seconds']
    span = f'{elapsed:.2f} 秒' if elapsed is not None else '暂无有效时间区间'
    review_time = f'{t["review_worker_seconds"]:.2f} 秒' if 'review_worker_seconds' in t else '未单列'
    repairs = f'显式返工 {t["rework_count"]}'
    if 'explicit_rework_count' in t:
        explicit = t['explicit_rework_count']
        repairs = f'返工 {t["rework_count"]} 次（显式 {explicit}，复审确认的续接或切换 {t["rework_count"] - explicit}）'
    lines = [
        f'工作项 {report["work_item_id"]}  类别 {a["category"] or "未设置"}',
        f'批次并发上限 {limits["capacity"]}  批内审核预留 {limits["reserve"]}  '
        f'待审上限 {limits["max_pending"] or "未启用"}',
        f'任务 {t["total_tasks"]}  审核 {t["review_count"]}  {repairs}  '
        f'已计时 {t["timed_tasks"]}  未结束 {t["active_tasks"]}  缺有效时间 {t["untimed_tasks"]}  '
        f'另挂接 {t["linked_tasks"]}',
        f'已计时任务跨度 {span}  累计排队 {t["queue_seconds"]:.2f} 秒'
        f'（其中审核 {t["review_queue_seconds"]:.2f} 秒）',
        f'审核累计占槽 {review_time}。个人投入和等待时长未采集。',
        f'累计占槽 {t["worker_seconds"]:.2f} 秒  有任务执行 {t["busy_seconds"]:.2f} 秒  '
        f'并行重叠 {t["overlap_seconds"]:.2f} 秒  峰值 {t["peak_parallel"]}',
        '重叠时长只统计至少两路同时占槽的区间。评估节省时间还需串行对照。',
    ]
    if t['event_fallback_tasks']:
        lines.append(f'{t["event_fallback_tasks"]} 项按旧运行事件估算，排队可能包括准备工作区的时间。')
    if a['category']:
        lines.append(f'同类历史首审（近 {a["window_days"]} 天，排除本批）  未匹配当前开发模型 {a["unclassified"]}')
    for row in a['models']:
        rate = '暂无' if row['pass_rate'] is None else f'{row["pass_rate"]:.1%}'
        lines.append(f'  {row["model"]}  通过 {row["passed"]}/{row["samples"]}（{rate}）  '
                     f'{row["batches"]} 批  覆盖 {row["coverage"]:.1%}  执行未成功 {row["execution_failed"]}  '
                     f'未审 {row["unreviewed"]}  无效 {row["invalid"]}' + ('  未达门槛' if row['exclusions'] else ''))
    lines.append(f'模型建议  {a["recommended_model"] or "暂无"}  {a["reason"]}')
    return '\n'.join(lines)
