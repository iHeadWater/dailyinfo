"""Check that the tests guarding this branch's fixes can actually fail.

Each probe breaks one line of production code and asserts that a named test
goes red. A fix whose mutation leaves the suite green is a fix nothing
verifies -- and that, not any single bug, is what every review round on this
branch kept finding: a pin that never applied, a redaction with no test, a
test that could not fail.

Prose review found those; this script is meant to, from now on.

Run with a clean working tree: it edits files and restores them.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent


@dataclass(frozen=True)
class Probe:
    """One invariant, the edit that breaks it, and the test that must notice."""

    label: str
    path: str
    old: str
    new: str
    test: str


PROBES: tuple[Probe, ...] = (
    Probe(
        # The original finding: deleting the wiring from main() left the suite
        # green, so a refactor could have disabled the fallback silently.
        label="the fallback key comes from the getter, not a literal",
        path="scripts/run_pipelines.py",
        old="    glm_key = _get_glm_key()",
        new='    glm_key = ""',
        test=(
            "tests/test_run_pipelines.py"
            "::test_call_ai_uses_deepseek_primary_glm_fallback"
        ),
    ),
    Probe(
        # startswith("your_") passed this test's predecessor while accepting
        # the placeholder .env.example actually ships.
        label="placeholder keys are rejected on the environment path",
        path="scripts/run_pipelines.py",
        old='    key = os.environ.get("GLM_API_KEY", "")\n    if key and "your_" not in key:',
        new='    key = os.environ.get("GLM_API_KEY", "")\n    if key:',
        test=("tests/test_run_pipelines.py::test_load_glm_key_rejects_env_placeholder"),
    ),
    Probe(
        # The last unredacted provider string in the four scripts, and the
        # second time a security fix on this branch shipped without a test.
        label="a failed send redacts and bounds the response body",
        path="scripts/push_to_discord.py",
        old="{one_line(resp.text, DISCORD_BOT_TOKEN)[:BODY_EXCERPT_CHARS]}",
        new="{resp.text}",
        test=(
            "tests/test_push_to_discord.py"
            "::test_send_failure_redacts_and_bounds_the_response_body"
        ),
    ),
    Probe(
        # The isolation has to be asserted, or a future conftest edit that
        # stops applying it is invisible until someone's suite goes red.
        label="the suite reads .env from a temp dir, not the repository",
        path="tests/conftest.py",
        old='        ("run_pipelines", "PROJECT_ROOT", str(tmp_path)),',
        new='        ("run_pipelines", "PROJECT_ROOT", str(REPO_ROOT)),',
        test=(
            "tests/test_env_isolation.py"
            "::test_run_pipelines_reads_a_env_from_a_temp_dir"
        ),
    ),
    Probe(
        # A behaviour change described as a logging change: an empty
        # generation now skips the push instead of sending a bare header.
        label="an empty generation is not pushed",
        path="scripts/backfill_push.py",
        old="    if not content:",
        new="    if False:",
        test=(
            "tests/test_backfill_push.py"
            "::test_empty_generation_is_logged_as_skipped_not_as_a_failure"
        ),
    ),
    Probe(
        # The default batch size never reached the sources, so each one sent
        # its whole article list in a single AI call. Found by running the
        # real pipeline, not by any unit test -- which is why it gets a pin.
        label="the documented batch size reaches a source that does not set one",
        path="scripts/datasource.py",
        old="        merged = {**defaults, **config}",
        new="        merged = dict(config)",
        test=(
            "tests/test_datasource_rss.py"
            "::test_get_batches_honours_the_default_batch_size"
        ),
    ),
    Probe(
        # A cap bound alone cannot tell the word-boundary cut apart from the
        # cap // 2 floor; the prose fixture pins which one fired.
        label="the deep-content cut lands on a word boundary",
        path="scripts/datasource.py",
        old='                        plain.rfind(" ", 0, self.max_content_chars),',
        new="                        -1,",
        test=(
            "tests/test_datasource_rss.py"
            "::test_use_content_per_source_cap_overrides_default"
        ),
    ),
    Probe(
        # Duplicate feed rows arrive from historical re-subscriptions; without
        # the entry-count ordering the pipeline reads the last duplicate,
        # whose history can be shorter than the richest one.
        label="duplicate feed URLs resolve to the richest history",
        path="scripts/datasource.py",
        old='            "GROUP BY f.id ORDER BY entry_count DESC, f.id ASC"',
        new='            "GROUP BY f.id ORDER BY f.id DESC"',
        test=(
            "tests/test_datasource_utils.py"
            "::test_build_feed_url_map_prefers_the_richest_duplicate"
        ),
    ),
    Probe(
        # A use_content template may only use placeholders the deep-content
        # path substitutes; anything else reaches the model verbatim.
        label="a use_content template stays deep-compatible",
        path="config/sources.json",
        old="（来自 Latent Space 的 AINews 日报）",
        new="（来自 Latent Space 的 AINews 日报）{count}",
        test="tests/test_run_pipelines.py"
        "::test_every_source_prompt_template_resolves",
    ),
    Probe(
        # Without this clause the model occasionally translates English paper
        # titles into Chinese; the briefing then loses the string readers use
        # to find the paper.
        label="paper titles stay in the original language",
        path="config/sources.json",
        old="不要翻译标题",
        new="可以翻译标题",
        test="tests/test_run_pipelines.py"
        "::test_one_line_summary_forbids_title_translation",
    ),
    Probe(
        # Mixed blog feeds would otherwise fill the use_content LIMIT 3
        # window with non-weekly posts.
        label="title_contains is applied in SQL before the item limit",
        path="scripts/datasource.py",
        old='            clause += " AND instr(title, ?) > 0"',
        new="            pass",
        test=(
            "tests/test_datasource_rss.py"
            "::test_title_contains_keeps_only_matching_entries"
        ),
    ),
    Probe(
        # Pipeline 4 constructs datasources without FreshRSS, so RSS in the
        # code category fetches nothing unless this helper runs first.
        label="code RSS sources are read through FreshRSS",
        path="scripts/run_pipelines.py",
        old=(
            "    saved += _process_code_rss_sources(\n"
            "        cfg, defaults, templates, model_default, collector\n"
            "    )"
        ),
        new="    saved += 0",
        test=(
            "tests/test_freshrss_admin.py"
            "::test_code_pipeline_subscribes_rss_and_uses_deep_content"
        ),
    ),
    Probe(
        # Tolerant matching would treat the query-stripped base URL as the
        # same feed; a section feed must be matched exactly.
        label="subscription matching is exact, not query-stripped",
        path="scripts/freshrss_admin.py",
        old=(
            'present = db.execute("SELECT 1 FROM feed WHERE url = ?", [url]).fetchone()'
        ),
        new=(
            'present = db.execute("SELECT 1 FROM feed WHERE url = ?", '
            '[url.split("?")[0]]).fetchone()'
        ),
        test="tests/test_freshrss_admin.py"
        "::test_ensure_subscription_ignores_query_stripped_variants",
    ),
    Probe(
        # A helper nothing calls is a helper that does nothing: the wiring
        # into the category pipeline needs its own pin.
        label="the category run reaches the subscription sync",
        path="scripts/run_pipelines.py",
        old="    for name in _ensure_rss_subscriptions(cfg, db, category):",
        new="    for name in []:",
        test="tests/test_freshrss_admin.py"
        "::test_a_category_run_subscribes_and_resolves_in_the_same_run",
    ),
    Probe(
        # Without the commit the row is rolled back when the pipeline closes
        # the connection: the log line still says "subscribed" every run.
        label="a subscription is committed, not just inserted",
        path="scripts/freshrss_admin.py",
        old="    db.commit()\n",
        new="",
        test="tests/test_freshrss_admin.py::test_ensure_subscription_inserts_missing_feed",
    ),
    Probe(
        # The original silent-loss bug: one failed source raised out of
        # finalization, so the whole category went missing from both sinks.
        label="a failed source does not take its category down",
        path="scripts/run_pipelines.py",
        old='        action = "partial" if collector.results else "failed"',
        new=(
            "        raise PublicationIntegrationError(\n"
            '            f"{category} publication not finalized: "\n'
            '            + "; ".join(collector.failures)\n'
            "        )"
        ),
        test=(
            "tests/test_publication_unified.py"
            "::test_source_failure_publishes_the_successful_part"
        ),
    ),
    Probe(
        # A repeat the collector keeps makes validate_bundle reject the whole
        # bundle, which costs the category both sinks at once.
        label="a repeated item is dropped before the bundle is validated",
        path="scripts/publication/pipeline.py",
        old="            if identity.item_id in seen:",
        new="            if False:",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_repeated_item_is_dropped_before_it_reaches_the_bundle"
        ),
    ),
    Probe(
        # Seen state never expires: committing a failed item drops it for good
        # instead of leaving it for the next run to retry.
        label="a failed item is not marked seen",
        path="scripts/run_pipelines.py",
        old="    collector.defer_seen(ds, [result.raw_item for result in published])",
        new="    collector.defer_seen(ds, items)",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_failed_item_is_not_marked_seen"
        ),
    ),
    Probe(
        # A source that could not be fetched is absent from the bundle, so
        # without this the gap is invisible and the run still exits 0.
        label="a fetch failure is recorded as a gap",
        path="scripts/run_pipelines.py",
        old=(
            '        collector.add_failure(f"{name}: fetch failed: {exc}")\n'
            "        _save_placeholder(\n"
            "            category,"
        ),
        new=("        _save_placeholder(\n" "            category,"),
        test=(
            "tests/test_publication_unified.py"
            "::test_a_fetch_failure_is_recorded_as_a_gap"
        ),
    ),
    Probe(
        # An unguarded fetch in the deep-content path aborts the category run
        # instead of recording one source's failure.
        label="a deep-content fetch failure is recorded, not raised",
        path="scripts/run_pipelines.py",
        old=(
            '        collector.add_failure(f"{name}: fetch failed: {exc}")\n'
            "        return 1"
        ),
        new="        raise",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_deep_content_fetch_failure_does_not_kill_the_category"
        ),
    ),
    Probe(
        # Without the per-run reset a gap from an earlier run in the same
        # process keeps the exit code non-zero forever.
        label="gaps are reset at the start of a run",
        path="scripts/run_pipelines.py",
        old="    PUBLICATION_GAPS = []",
        new="    pass",
        test=("tests/test_publication_unified.py::test_main_resets_gaps_between_runs"),
    ),
    Probe(
        label="a code fetch failure is recorded as a gap",
        path="scripts/run_pipelines.py",
        old='            collector.add_failure(f"{ds.name}: fetch failed")',
        new="            pass",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_code_source_fetch_failure_is_recorded_as_a_gap"
        ),
    ),
    Probe(
        label="a resource news fetch failure is recorded as a gap",
        path="scripts/run_pipelines.py",
        old=(
            '                collector.add_failure(f"{ds.name}: fetch failed: {exc}")\n'
            "                continue"
        ),
        new="                continue",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_resource_news_source_fetch_failure_is_recorded_as_a_gap"
        ),
    ),
    Probe(
        # The resume command only knows what it recovered through its own
        # collector; without the wiring it reports success and posts nothing.
        label="resume collects the run's own output",
        path="scripts/resume_publication.py",
        old="            collector=collector,",
        new="            collector=None,",
        test=("tests/test_resume_publication.py::test_resume_drives_the_real_dispatch"),
    ),
    Probe(
        # A chunk has to be judged by the items it rendered, not by its source
        # name: a re-run of a covered source still brings new prose.
        label="a chunk whose own items are new reaches the merged body",
        path="scripts/run_pipelines.py",
        old="        if set(part.item_ids) - bundle_ids",
        new="        if False",
        test=(
            "tests/test_publication_unified.py"
            "::test_new_items_of_a_covered_source_reach_the_body"
        ),
    ),
    Probe(
        # The delta is the recovered source's chunk, not everything the run
        # happened to render.
        label="the resume delta carries only the resumed source",
        path="scripts/resume_publication.py",
        old=("        if part.source_name == source and set(part.item_ids) & added"),
        new="        if set(part.item_ids) & added",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_posts_only_the_requested_source_chunk"
        ),
    ),
    Probe(
        # A failed write that still marks the item seen loses it for good.
        label="a failed write does not mark the item seen",
        path="scripts/run_pipelines.py",
        old="    collector.defer_seen(ds, [result.raw_item for result in published])",
        new="    collector.defer_seen(ds, [result.raw_item for result in structured_results])",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_write_failure_leaves_that_source_fetchable"
        ),
    ),
    Probe(
        # Resuming must not re-run (and re-bill) the sources it was not asked
        # about.
        label="a resume dispatches only the source it was given",
        path="scripts/run_pipelines.py",
        old=(
            '    for source_cfg in _filter_sources(cfg, category, "scrape", "api"):\n'
            "        ds = DataSource.create(source_cfg, defaults)\n"
            "        if only_source is not None and ds.name != only_source:\n"
            "            continue"
        ),
        new=(
            '    for source_cfg in _filter_sources(cfg, category, "scrape", "api"):\n'
            "        ds = DataSource.create(source_cfg, defaults)\n"
            "        if False:\n"
            "            continue"
        ),
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_dispatches_only_the_requested_source"
        ),
    ),
    Probe(
        # The delta is what the merge kept, not what the run rendered.
        label="the resume delta is what the merge kept",
        path="scripts/resume_publication.py",
        old="        if part.source_name == source and set(part.item_ids) & added",
        new="        if part.source_name == source",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_does_not_post_a_chunk_the_merge_dropped"
        ),
    ),
    Probe(
        # Without the force override, a low-frequency source is skipped by its
        # own recent archive and a resume silently does nothing.
        label="force bypasses the low-frequency skip",
        path="scripts/run_pipelines.py",
        old=(
            "    if _is_forced(name):\n"
            "        return False\n"
            "    pushed_dir = PUSHED_DIR / category"
        ),
        new=(
            "    if False:\n"
            "        return False\n"
            "    pushed_dir = PUSHED_DIR / category"
        ),
        test=(
            "tests/test_publication_unified.py"
            "::test_force_bypasses_the_low_frequency_skip"
        ),
    ),
    Probe(
        # Without the seed, a chunk mixing an already-published item with a new
        # one is appended whole and duplicates the old item's prose.
        label="the run is seeded with what the day already carries",
        path="scripts/run_pipelines.py",
        old=(
            '        log(f"  [publication] cannot read {category}-{DATE} for seeding: {exc}")\n'
            "        return set()\n"
            "    return {item.id for item in bundle.items}"
        ),
        new=(
            '        log(f"  [publication] cannot read {category}-{DATE} for seeding: {exc}")\n'
            "        return set()\n"
            "    return set()"
        ),
        test=(
            "tests/test_publication_unified.py"
            "::test_a_refetched_published_item_is_not_rendered_again"
        ),
    ),
    Probe(
        # Conservatively matching any "⚠️" lets a notice replace a real
        # briefing that happens to mention one.
        label="a notice does not overwrite a real briefing",
        path="scripts/run_pipelines.py",
        old="    if existing and not _is_placeholder_text(existing):",
        new="    if False:",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_notice_does_not_overwrite_a_real_briefing"
        ),
    ),
    Probe(
        # An unopenable database used to look exactly like an empty fetch.
        label="an unopenable FreshRSS DB is recorded as a gap",
        path="scripts/run_pipelines.py",
        old=(
            "            publication_collector.add_failure(\n"
            '                f"{category}: cannot open the FreshRSS DB ({e})"\n'
            "            )"
        ),
        new="            pass",
        test=(
            "tests/test_publication_unified.py"
            "::test_an_unopenable_freshrss_db_is_recorded_as_a_gap"
        ),
    ),
    Probe(
        # A source with no type is "known" but never dispatched, so a resume
        # would report a successful no-op.
        label="resume rejects a source it cannot dispatch",
        path="scripts/resume_publication.py",
        old='        and source.get("type") in ("rss", "scrape", "api")',
        new="        and True",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_rejects_a_source_it_cannot_dispatch"
        ),
    ),
    Probe(
        # Returning on the first failure skipped the delivery of the part that
        # had already merged.
        label="a partial resume still delivers what merged",
        path="scripts/resume_publication.py",
        old="    elif delta:",
        new="    elif delta and not collector.failures:",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_delivers_the_part_that_merged_before_reporting_failure"
        ),
    ),
    Probe(
        # Without the lock two writers load the same base and one contribution
        # is lost.
        label="the store lock excludes a second writer",
        path="scripts/run_pipelines.py",
        old=(
            "                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "                break"
        ),
        new="                pass\n                break",
        test=(
            "tests/test_publication_unified.py"
            "::test_the_store_lock_excludes_a_second_writer"
        ),
    ),
    Probe(
        # Without the void, a briefing that gained content after delivery stays
        # "success" and neither sink ever sends it.
        label="a merged briefing is delivered again",
        path="scripts/run_pipelines.py",
        old="                for sink in _void_delivery_state(publication_id):",
        new="                for sink in []:",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_merged_briefing_is_actually_delivered"
        ),
    ),
    Probe(
        # Voiding an unchanged briefing queues a full repost for nothing.
        label="an unchanged re-publication is not voided",
        path="scripts/run_pipelines.py",
        old="            if existing is not None and _content_changed(existing, bundle):",
        new="            if existing is not None:",
        test=(
            "tests/test_publication_unified.py"
            "::test_an_unchanged_briefing_stays_delivered"
        ),
    ),
    Probe(
        # Without the attempt check, a send that started before a merge records
        # its pre-merge outcome and the tombstone is gone.
        label="an in-flight send cannot overwrite a merge",
        path="scripts/publication/publishers.py",
        old="        self.store.record_result(result, expected=pending)",
        new="        self.store.record_result(result)",
        test=(
            "tests/test_publication_unified.py"
            "::test_an_inflight_send_cannot_overwrite_a_merge"
        ),
    ),
    Probe(
        # A void that failed silently leaves the day marked delivered forever.
        label="a failed void is recorded as a gap",
        path="scripts/run_pipelines.py",
        old='            log(f"  [delivery] could not void {briefing_id}:{sink}: {exc}")\n            failed.append(sink)',
        new='            log(f"  [delivery] could not void {briefing_id}:{sink}: {exc}")',
        test=(
            "tests/test_publication_unified.py"
            "::test_a_void_failure_is_recorded_as_a_gap"
        ),
    ),
    Probe(
        # Resume's own record write is the one sink write that could bypass the
        # attempt check, so a merge landing mid-send was erased by it.
        label="the resume delta records its own attempt",
        path="scripts/resume_publication.py",
        old="            expected=pending,\n        )",
        new="        )",
        test=(
            "tests/test_resume_publication.py"
            "::test_a_merge_during_the_resume_send_wins"
        ),
    ),
    Probe(
        # A resume that merged everything but delivered nothing must not report
        # success: the day still has no Discord content.
        label="a resume reports a delivery that is still missing",
        path="scripts/resume_publication.py",
        old="        if missing:",
        new="        if False:",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_signals_a_delivery_that_is_still_missing"
        ),
    ),
    Probe(
        # A delta cannot speak for content another writer merged while the
        # resume was working; claiming it loses that content.
        label="a resume does not claim a day another writer extended",
        path="scripts/resume_publication.py",
        old="    if delta and carries_the_day and uncovered:",
        new="    if False:",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_does_not_claim_a_day_another_writer_extended"
        ),
    ),
    Probe(
        # Counting a transport failure as "skipped" reported the day as
        # delivered and exited 0.
        label="a failed send is counted as failed",
        path="scripts/push_to_discord.py",
        old=(
            "                failed += 1\n"
            '                detail = f": {result.error}" if result.error else ""'
        ),
        new=(
            "                pass\n"
            '                detail = f": {result.error}" if result.error else ""'
        ),
        test=(
            "tests/test_publication_unified.py"
            "::test_push_reports_a_failed_send_as_failed"
        ),
    ),
    Probe(
        # The coverage check ran before the Web render; a co-writer merging in
        # that window was adopted by begin_attempt and claimed as delivered.
        label="coverage is re-checked right before the send",
        path="scripts/resume_publication.py",
        old="    if current - covered_ids:",
        new="    if False:",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_rechecks_coverage_right_before_posting"
        ),
    ),
    Probe(
        # The refusal path refreshes the one sink that can be repaired without
        # another command; dropping it leaves the site stale and silent.
        label="a refused resume still refreshes the Web sink",
        path="scripts/resume_publication.py",
        old=(
            "        # The site renders the whole bundle, so refreshing it here "
            "is safe and\n"
            "        # useful even though Discord cannot be claimed.\n"
            "        _publish_web(category)"
        ),
        new="        pass",
        test=(
            "tests/test_resume_publication.py"
            "::test_resume_does_not_claim_a_day_another_writer_extended"
        ),
    ),
    Probe(
        # Joining an item's lines with the item separator puts a blank line
        # between a title and its quote, which Discord renders as two blocks.
        label="an item's title and quote stay together",
        path="scripts/run_pipelines.py",
        old='        blocks.append("\\n".join(lines))',
        new='        blocks.append("\\n\\n".join(lines))',
        test=(
            "tests/test_publication_unified.py"
            "::test_rendered_items_keep_the_title_and_its_quote_together"
        ),
    ),
    Probe(
        # An unreadable store used to escape as a traceback from mid-command.
        label="an unreadable store is reported, not raised",
        path="scripts/resume_publication.py",
        old='    except Exception as exc:\n        log(f"cannot read {briefing_id}: {exc}")\n        return None',
        new="    except Exception as exc:\n        raise",
        test=(
            "tests/test_resume_publication.py"
            "::test_the_helper_reports_an_unreadable_store_instead_of_raising"
        ),
    ),
    Probe(
        # A gap that does not reach the exit code is a gap cron cannot see.
        label="a canonical gap keeps the run non-zero",
        path="scripts/run_pipelines.py",
        old=(
            "0 if total_saved > 0 and failed_pipelines == 0 "
            "and not PUBLICATION_GAPS else 1"
        ),
        new="0 if total_saved > 0 and failed_pipelines == 0 else 1",
        test=(
            "tests/test_publication_unified.py"
            "::test_a_canonical_gap_makes_run_exit_nonzero"
        ),
    ),
    Probe(
        # Folding failed sources into "missing" (or dropping the count) was
        # the shape of the old summary; the point of this one is that a
        # source that failed is named as failed, not just absent.
        label="the summary lists the sources that failed to fetch or summarize",
        path="scripts/push_to_discord.py",
        old='                f"⚠️ 抓取或摘要失败 ({len(failed_list)}):",',
        new='                f"⚠️ 抓取或摘要失败:",',
        test=(
            "tests/test_push_to_discord.py"
            "::test_build_push_summary_lists_failed_sources_apart_from_missing"
        ),
    ),
    Probe(
        # Posting the summary outside the success gate would double it on
        # every later run of the day (skipped deliveries included).
        label="the source summary is only posted by the run that delivered",
        path="scripts/push_to_discord.py",
        old='            if result.status == "success" and category in SUMMARY_CATEGORIES:',
        new="            if category in SUMMARY_CATEGORIES:",
        test=(
            "tests/test_push_to_discord.py" "::test_no_summary_when_the_delivery_fails"
        ),
    ),
    Probe(
        # The archive consumes the day's evidence; a forced redelivery that
        # rescans it reports every bundle-less source as "missing" and
        # overwrites the good sidecar with that.
        label="an archived day is not rescanned for the summary",
        path="scripts/push_to_discord.py",
        old="                if not already_archived:",
        new="                if True:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_forced_redelivery_does_not_rescan_an_archived_day"
        ),
    ),
    Probe(
        # A delivered day must not re-post its summary on every forced
        # redelivery: the record's posted flag is what keeps it silent.
        label="an archived day does not re-post a delivered summary",
        path="scripts/push_to_discord.py",
        old="                    elif record.summary_posted:",
        new="                    elif False:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_forced_redelivery_does_not_rescan_an_archived_day"
        ),
    ),
    Probe(
        # The record also carries the repair path: a summary that never went
        # out is rebuilt from it instead of staying missing forever.
        label="a summary that never went out is repaired from the record",
        path="scripts/push_to_discord.py",
        old="                    if record is None:",
        new="                    if True:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_missing_summary_is_repaired_by_a_forced_redelivery"
        ),
    ),
    Probe(
        # The retry rides the same relaxed contract as the first call; a
        # digest that only arrived on the retry must not be rejected by a
        # stricter parse and degrade to a placeholder.
        label="the deep-content retry keeps the relaxed contract",
        path="scripts/run_pipelines.py",
        old="                    allow_literal_newlines=True,",
        new="                    allow_literal_newlines=False,",
        test=(
            "tests/test_run_pipelines.py"
            "::test_the_deep_content_retry_keeps_markdown_in_the_summary"
        ),
    ),
    Probe(
        # A repair that cannot render (config broken after delivery) used to
        # exit 0 with no summary and no record of why.
        label="a repair without a readable config is reported",
        path="scripts/push_to_discord.py",
        old='        errors.append("来源配置不可读，来源总结无法生成")',
        new="        pass",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_repair_without_a_readable_config_is_reported"
        ),
    ),
    Probe(
        # The header must count what the list renders: a stored record can
        # name a source the config no longer has.
        label="the summary header counts the rendered list",
        path="scripts/push_to_discord.py",
        old="    pushed_list = [n for n in configured_names if n in pushed_set]",
        new="    pushed_list = list(pushed_set)",
        test=(
            "tests/test_push_to_discord.py"
            "::test_the_summary_count_reflects_the_rendered_list"
        ),
    ),
    Probe(
        # A record with an unknown status value must be dropped whole; kept,
        # the row silently disappears from every bucket.
        label="an untrusted source-status record is dropped",
        path="scripts/push_to_discord.py",
        old=(
            '            or row.get("status")'
            ' not in ("pushed", "no_update", "failed", "missing")'
        ),
        new="            or False",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_malformed_source_status_record_is_not_used"
        ),
    ),
    Probe(
        # Same defect class as the scan and archive read sites: an unreadable
        # leftover in the bundleless branch used to raise out of main() and
        # kill every later category.
        label="an unreadable leftover counts as a real pending file",
        path="scripts/push_to_discord.py",
        old="        except (OSError, UnicodeDecodeError):",
        new="        except OSError:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_non_utf8_leftover_does_not_crash_a_bundleless_category"
        ),
    ),
    Probe(
        # The handler itself used to raise (one_line without its secret
        # argument), turning a reported failure into a mislabelled delivery
        # failure -- the exact shape this branch's reviews keep finding.
        label="the sidecar writer reports its own failure",
        path="scripts/push_to_discord.py",
        old="源状态文件写入失败: {one_line(str(exc), DISCORD_BOT_TOKEN)}",
        new="源状态文件写入失败: {one_line(str(exc))}",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_real_sidecar_write_error_is_reported_not_raised"
        ),
    ),
    Probe(
        # The two marker tuples live in different modules and are kept in
        # sync by hand; a rename on either side must fail this test rather
        # than silently reclassify failed sources as missing.
        label="the failure markers stay in sync with the run notices",
        path="scripts/push_to_discord.py",
        old='    ("⚠️ 获取失败", "fetch_failed"),',
        new='    ("⚠️ 取回失败", "fetch_failed"),',
        test=(
            "tests/test_push_to_discord.py"
            "::test_failure_markers_match_the_run_notices"
        ),
    ),
    Probe(
        # A low-frequency source the run skipped has no file today; without
        # the lookback check the summary reports it as a missing briefing.
        label="a low-frequency skip reads as no_update, not missing",
        path="scripts/push_to_discord.py",
        old=(
            "            if lookback > 24 and "
            "_pushed_within_lookback(category, name, lookback):"
        ),
        new="            if False:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_low_frequency_source_skipped_by_the_run_reads_as_no_update"
        ),
    ),
    Probe(
        # An unreadable config used to vanish the summary silently: no
        # message, no sidecar, exit 0.
        label="an unreadable source config is reported",
        path="scripts/push_to_discord.py",
        old="    if not statuses:",
        new="    if False:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_a_sources_config_failure_is_reported"
        ),
    ),
    Probe(
        # The deep-content contract asks for multi-line Markdown; without
        # strict=False a literal newline in the JSON string loses the digest
        # to a retry that produces the same bytes.
        label="a literal newline inside the summary still parses",
        path="scripts/publication/pipeline.py",
        old="json.loads(_strip_json_fence(raw), strict=not allow_literal_newlines)",
        new="json.loads(_strip_json_fence(raw))",
        test=(
            "tests/test_publication_pipeline.py"
            "::test_a_literal_newline_inside_the_summary_parses"
        ),
    ),
    Probe(
        # The legacy Markdown files are archived at delivery, so the bundle is
        # the only surviving record of which sources had content.
        label="the pushed list comes from the canonical bundle",
        path="scripts/push_to_discord.py",
        old="    pushed = {item.source.name for item in bundle.items}",
        new="    pushed = set()",
        test=(
            "tests/test_push_to_discord.py"
            "::test_the_summary_counts_a_source_whose_file_was_archived"
        ),
    ),
    Probe(
        # An empty sidecar still parses; only the row assertion catches a
        # writer that stopped recording the sources.
        label="the source-status sidecar records a row per source",
        path="scripts/push_to_discord.py",
        old='        "sources": [status.to_dict() for status in statuses],',
        new='        "sources": [],',
        test=(
            "tests/test_push_to_discord.py"
            "::test_the_source_status_sidecar_records_every_source"
        ),
    ),
    Probe(
        # Relaxing the wrong call site (or all of them) would let model
        # Markdown leak into papers/code summaries, which the renderers there
        # do not expect; only the deep-content call may keep it.
        label="the deep-content prompt keeps Markdown inside the summary",
        path="scripts/run_pipelines.py",
        old=(
            "        prompt = structured_prompt("
            "base, entries, [ref], markdown_summary=True)"
        ),
        new="        prompt = structured_prompt(base, entries, [ref])",
        test=(
            "tests/test_run_pipelines.py"
            "::test_only_the_deep_content_prompt_keeps_markdown_in_the_summary"
        ),
    ),
    Probe(
        # The site files Items by the date prefix of published_at, and the
        # production window runs before 08:00 Shanghai, when UTC is still the
        # previous day; a UTC representation empties the site's latest day.
        label="Web timestamps are represented in the content timezone",
        path="scripts/publication/web.py",
        old=(
            "    return datetime.fromisoformat(text)"
            ".astimezone(WEB_CONTENT_TIMEZONE).isoformat()"
        ),
        new="    return datetime.fromisoformat(text).isoformat()",
        test=(
            "tests/test_publication_web.py"
            "::test_item_date_prefix_matches_the_briefing_date_in_the_pre_dawn_window"
        ),
    ),
    Probe(
        # The checkout is the durable membership record; content imported
        # from an earlier data root lives only there.  Without the merge, a
        # re-published identity stripped the older Briefing's back-reference
        # and the site's bidirectional validation failed the category closed.
        label="a re-published Item keeps the checkout's recorded membership",
        path="scripts/publication/web.py",
        old="            membership |= set(self._recorded_briefing_ids(path))",
        new="            pass",
        test=(
            "tests/test_publication_web.py"
            "::test_republish_viewed_from_a_later_data_root_preserves_membership"
        ),
    ),
    Probe(
        # The reconciliation path removes the Item from ONE briefing.  Not
        # discarding that briefing's membership lets it survive into the
        # file, whose Briefing no longer lists the Item -- the mirror-image
        # validation failure that blocks the category on every retry.
        label="a reconciliation removes only its own briefing's membership",
        path="scripts/publication/web.py",
        old="            membership.discard(excluding)",
        new="            pass",
        test=(
            "tests/test_publication_web.py"
            "::test_briefing_update_that_drops_an_item_keeps_other_roots_membership"
        ),
    ),
    Probe(
        # Without the resolve check, a membership whose Briefing file is gone
        # is preserved on every re-publish and the site's validator rejects
        # the pair closed forever; dropping it is the only self-heal.
        label="an unresolvable recorded membership is dropped",
        path="scripts/publication/web.py",
        old="            or self._briefing_still_claims(briefing_id, item.id)",
        new="            or True",
        test=(
            "tests/test_publication_web.py"
            "::test_union_drops_a_recorded_membership_whose_briefing_file_is_gone"
        ),
    ),
    Probe(
        # The resolve check has two halves: the Briefing file exists AND it
        # still lists the Item.  A file that dropped the Item fails the site's
        # forward check just like a missing file; only the second half of the
        # condition catches it.
        label="a Briefing that dropped the Item no longer counts as a claim",
        path="scripts/publication/web.py",
        old="        return claims is not None and item_id in claims",
        new="        return claims is not None",
        test=(
            "tests/test_publication_web.py"
            "::test_union_drops_a_membership_the_briefing_no_longer_lists"
        ),
    ),
    Probe(
        # A wall-clock anchor slides the window forward over a stale store --
        # the exact outage that empties a public site.  The cutoff has to
        # follow the newest content the store holds instead.
        label="the retention cutoff is anchored to the newest content",
        path="scripts/publication/web.py",
        old="        newest = max(briefing.date for briefing in briefings)",
        new="        newest = datetime.now(WEB_CONTENT_TIMEZONE).date()",
        test=(
            "tests/test_publication_web.py"
            "::test_window_anchor_follows_the_newest_content_not_the_clock"
        ),
    ),
    Probe(
        # The cutoff day itself is inside the window; shifting the comparison
        # by one silently shortens the site by a day.
        label="the cutoff day itself stays inside the window",
        path="scripts/publication/web.py",
        old="                if briefing_date is None or briefing_date >= cutoff:",
        new="                if briefing_date is None or briefing_date > cutoff:",
        test=(
            "tests/test_publication_web.py"
            "::test_window_prunes_content_older_than_seven_days"
        ),
    ),
    Probe(
        # Deleting an expired Item a surviving Briefing still lists fails the
        # site's forward membership check and blocks every retry.
        label="an expired item a surviving briefing lists is kept",
        path="scripts/publication/web.py",
        old="                if expired and item_id not in claims and path not in reserved:",
        new="                if expired and path not in reserved:",
        test=(
            "tests/test_publication_web.py"
            "::test_window_keeps_an_expired_item_a_living_briefing_still_claims"
        ),
    ),
    Probe(
        # The transaction must not delete what it is writing: a reconciled
        # Item the sweep also planned to delete breaks rollback (expected
        # content vs. absent file) and leaves the worktree dirty.
        label="a path the transaction is writing is never deleted",
        path="scripts/publication/web.py",
        old="                if expired and item_id not in claims and path not in reserved:",
        new="                if expired and item_id not in claims:",
        test=(
            "tests/test_publication_web.py"
            "::test_window_deletion_rolls_back_with_the_transaction"
        ),
    ),
    Probe(
        # A rewritten shared Briefing still exists at its path but claims only
        # the ids it still lists; keeping item references on bare file
        # existence deadlocks the site's reverse membership check.
        label="a rewritten shared briefing stops claiming the items it dropped",
        path="scripts/publication/web.py",
        old="                    if item_id in claims_by_briefing.get(ref, frozenset())",
        new="                    if ref in claims_by_briefing",
        test=(
            "tests/test_publication_web.py"
            "::test_window_strips_a_rewritten_shared_briefing_from_its_items"
        ),
    ),
    Probe(
        # A shared Briefing file carries the other publisher's fenced
        # section; deleting the whole file destroys content this publisher
        # does not own.
        label="a shared expired briefing is rewritten, not deleted",
        path="scripts/publication/web.py",
        old='        return "rewritten", rendered.encode("utf-8"), tuple(foreign_ids)',
        new='        return "deleted", None, ()',
        test=(
            "tests/test_publication_web.py"
            "::test_expired_briefing_shared_with_the_other_publisher_keeps_their_section"
        ),
    ),
    Probe(
        # A pruned Briefing leaves a dangling reverse reference in every
        # surviving Item unless the sweep strips it; the site rejects the
        # pair closed from the other direction.
        label="pruned briefings are stripped from surviving items",
        path="scripts/publication/web.py",
        old="                if live_refs != briefing_ids:",
        new="                if False:",
        test=(
            "tests/test_publication_web.py"
            "::test_window_pruning_a_briefing_drops_it_from_surviving_items"
        ),
    ),
    Probe(
        # The skip check must recognize every failure notice the pipeline
        # writes, not just the no-content one: a fetch-failure placeholder
        # counted as a real briefing, so a re-run after a network outage
        # silently skipped the failed source for the rest of the day.
        label="every placeholder notice is regenerable on a re-run",
        path="scripts/run_pipelines.py",
        old="            if not _is_placeholder_text(text):",
        new='            if "📭 过去" not in text:',
        test=(
            "tests/test_run_pipelines.py"
            "::test_has_real_briefing_today_false_for_failure_placeholders"
        ),
    ),
    Probe(
        # A failed page must not advance the source watermark: the next run
        # has to resume from the last committed cursor instead of skipping
        # whatever was never stored.
        label="a failed page does not advance the watermark",
        path="scripts/conference_sync.py",
        old="            store.fail_run(run.run_id, outcome, message, now_ms=now_ms)",
        new="            store.finish_run(run.run_id, now_ms=now_ms)",
        test=(
            "tests/test_conference_sync.py"
            "::test_failed_page_does_not_advance_watermark_and_resumes"
        ),
    ),
    Probe(
        # A reply without readers must not be stored.  Deleting the gate would
        # let private reviews into the local record and any later briefing.
        label="a private review reply is not stored",
        path="scripts/conference_reviews.py",
        old="        if not reply_is_public(reply):\n            continue",
        new="        if False:\n            continue",
        test=("tests/test_conference_reviews.py::test_private_reply_is_not_stored"),
    ),
    Probe(
        # The streaming watermark can predate the review cutoff; without the
        # clamp the first incremental run re-reads the historical deadline
        # week.
        label="incremental reviews stop at the watch_from cutoff",
        path="scripts/conference_sync.py",
        old=(
            "                max(watch_from_ms, computed) if computed is not None "
            "else watch_from_ms"
        ),
        new="                computed",
        test=(
            "tests/test_conference_sync.py"
            "::test_incremental_reviews_never_reach_before_watch_from"
        ),
    ),
    Probe(
        # A sample reads the latest N submissions; advancing the streaming
        # watermark from it would skip everything between the real cursor and
        # the sample window.
        label="a review sample does not advance the streaming watermark",
        path="scripts/conference_store.py",
        old='            if run["mode"] != "review_sample" and candidate is not None:',
        new="            if candidate is not None:",
        test=(
            "tests/test_conference_sync.py"
            "::test_review_sample_uses_latest_n_and_marks_completed"
        ),
    ),
    Probe(
        # A bootstrap imports tens of thousands of old submissions; without
        # the baseline cutoff the AI queue would aim at all of them.
        label="a baseline submission is never queued for AI",
        path="scripts/conference_sync.py",
        old="    if baseline_cutoff is not None:\n        # Baseline papers",
        new="    if False:\n        # Baseline papers",
        test=(
            "tests/test_conference_sync.py"
            "::test_baseline_papers_are_not_queued_even_when_new_submissions_are_included"
        ),
    ),
    Probe(
        # A metadata-only page has no replies.  Treating that as an empty
        # review set would report a review change and re-render every paper.
        label="a metadata-only page preserves the stored reviews",
        path="scripts/conference_sync.py",
        old=(
            "            after_reviews = replies_by_forum.get(forum_id)\n"
            "            if not after_reviews:"
        ),
        new=(
            "            after_reviews = replies_by_forum.get(forum_id) or []\n"
            "            if False:"
        ),
        test=(
            "tests/test_conference_sync.py"
            "::test_metadata_only_page_does_not_report_a_review_change"
        ),
    ),
    Probe(
        # Marking rendered is the queue's acknowledgement.  Without it the
        # same event is pending forever and a retry never converges.
        label="a rendered briefing acknowledges its events",
        path="scripts/conference_ai_briefing.py",
        old="        store.mark_rendered(event_ids, filename, now_ms=now_ms)",
        new="        pass",
        test=(
            "tests/test_conference_ai_briefing.py"
            "::test_existing_file_skips_the_model_call"
        ),
    ),
    Probe(
        # Plain new submissions must stay in the deterministic listing unless
        # the source explicitly opts into AI summaries for them.
        label="plain new submissions are not AI events by default",
        path="scripts/conference_events.py",
        old=(
            "    if include_new_submissions and (\n"
            '        NEW_SUBMISSION in event_types or "PAPER_CONTENT_UPDATED" in event_types\n'
            "    ):"
        ),
        new="    if True:",
        test=(
            "tests/test_conference_sync.py"
            "::test_new_submission_does_not_call_ai_by_default"
        ),
    ),
    Probe(
        # A public review is untrusted text.  The sanitizer is the enforcement
        # boundary, not the prompt instruction.
        label="model output is sanitized before it is written",
        path="scripts/conference_ai_briefing.py",
        old=(
            "                content = _sanitize_conference_markdown(\n"
            "                    _clean_conference_briefing(\n"
            '                        str(call_ai(prompt, model=model, max_tokens=max_tokens) or "")\n'
            "                    )\n"
            "                )"
        ),
        new=(
            "                content = _clean_conference_briefing(\n"
            '                    str(call_ai(prompt, model=model, max_tokens=max_tokens) or "")\n'
            "                )"
        ),
        test=(
            "tests/test_conference_ai_briefing.py"
            "::test_render_sanitizes_the_model_output"
        ),
    ),
    Probe(
        # Per-reply truncation alone does not bound a paper with many replies;
        # the review count cap is the other half.
        label="a paper's review list is capped before rendering",
        path="scripts/conference_events.py",
        old="        reviews = reviews[-limit:]",
        new="        reviews = reviews",
        test=(
            "tests/test_conference_events.py"
            "::test_snapshot_caps_review_count_abstract_and_review_text"
        ),
    ),
    Probe(
        # A source name is interpolated into a briefing filename; config is
        # trusted, but a traversal component must still fail closed.
        label="an unsafe source name is rejected",
        path="scripts/conference_sync.py",
        old=(
            '        or not re.fullmatch(r"[A-Za-z0-9_.-]+", source)\n'
            '        or source in {".", ".."}'
        ),
        new="        or False\n        or False",
        test=(
            "tests/test_conference_sync.py"
            "::test_unsafe_source_name_is_invalid_config"
        ),
    ),
    Probe(
        # A crash after writing but before marking must reuse the file on the
        # next day; a date in the filename makes that impossible.
        label="the AI briefing filename is stable across days",
        path="scripts/conference_ai_briefing.py",
        old='        filename = f"{source}_ai_{_batch_hash(event_ids)}.md"',
        new='        filename = f"{source}_ai_{date}_{_batch_hash(event_ids)}.md"',
        test=(
            "tests/test_conference_ai_briefing.py"
            "::test_existing_file_skips_the_model_call"
        ),
    ),
    Probe(
        # A single pathological event must stop consuming model calls after
        # max_attempts instead of blocking the queue forever.
        label="a repeatedly failing event is quarantined",
        path="scripts/conference_store.py",
        old="                    f\"status = CASE WHEN attempts + 1 >= ? THEN 'failed' \"",
        new="                    f\"status = CASE WHEN 0 THEN 'failed' \"",
        test=(
            "tests/test_conference_ai_briefing.py"
            "::test_single_event_failure_is_quarantined_after_max_attempts"
        ),
    ),
    Probe(
        # The one-time seed must respect seed_limit; a large historical
        # database otherwise queues an unbounded model backlog.
        label="the one-time AI seed respects its limit",
        path="scripts/conference_store.py",
        old='"ORDER BY updated_ms DESC, forum_id LIMIT ?",',
        new='"ORDER BY updated_ms DESC, forum_id LIMIT 999999",',
        test=(
            "tests/test_conference_store.py"
            "::test_seed_review_events_honors_the_limit"
        ),
    ),
    Probe(
        # Without this branch the new conference category silently falls
        # through to the filename/date scanner and sends nothing.
        label="conference push uses the digest path",
        path="scripts/push_to_discord.py",
        old="        return push_conference_category(channel_id, date, strict=strict)",
        new="        return 0",
        test=(
            "tests/test_push_to_discord.py"
            "::test_push_category_delegates_conference_to_digest_path"
        ),
    ),
    Probe(
        # A delivered digest must archive its detailed source and sidecar;
        # otherwise the same 42 papers are sent again on the next run.
        label="a delivered conference digest is archived",
        path="scripts/push_to_discord.py",
        old="            _archive_conference_files(digest.files)",
        new="            pass",
        test=(
            "tests/test_push_to_discord.py"
            "::test_push_conference_sends_only_the_digest_and_archives"
        ),
    ),
    Probe(
        # conference must share the AI-news channel when no dedicated channel
        # is configured; without the fallback the category is skipped.
        label="conference falls back to the AI-news channel",
        path="scripts/push_to_discord.py",
        old='    if not channels.get("conference"):',
        new="    if False:",
        test=(
            "tests/test_push_to_discord.py"
            "::test_conference_channel_falls_back_to_ai_news"
        ),
    ),
    Probe(
        # No files must still produce the explicit no-update notice instead
        # of a silent zero.
        label="conference with no files sends a no-update notice",
        path="scripts/push_to_discord.py",
        old='        notice = f"📭 **会议** 频道：{date} 暂无新增投稿或评审变化"',
        new='        notice = ""',
        test=(
            "tests/test_push_to_discord.py"
            "::test_push_conference_no_files_sends_no_update_notice"
        ),
    ),
    Probe(
        # The AI briefing title may be model-truncated; the database title
        # is authoritative and must win.
        label="the database title wins over a truncated briefing title",
        path="scripts/conference_digest.py",
        old='                    title=str(summary.get("title") or paper["title"]),',
        new='                    title=paper["title"],',
        test=(
            "tests/test_conference_digest.py"
            "::test_database_title_overrides_truncated_briefing_title"
        ),
    ),
    Probe(
        # Reusing a complete sidecar is what keeps a second preview/push from
        # spending another model call on unchanged briefings.
        label="a complete one-liner sidecar is reused",
        path="scripts/conference_digest.py",
        old=('    if cached is not None and (cached.get("complete") or not generate):'),
        new="    if False:",
        test=("tests/test_conference_digest.py::test_sidecar_cache_is_reused"),
    ),
    Probe(
        # A long digest line is wrapped explicitly so terminal rendering does
        # not duplicate a wrapped line.
        label="conference quote lines are wrapped at sixty characters",
        path="scripts/conference_digest.py",
        old="        for line in _wrap_text(paper.one_line, width=60):",
        new="        for line in [paper.one_line]:",
        test=(
            "tests/test_conference_digest.py"
            "::test_quote_lines_are_wrapped_at_sixty_chars"
        ),
    ),
    Probe(
        # Without the success marker, catch-up retries a job that already
        # finished and the daily state never settles.
        label="a successful job is recorded for its scheduled day",
        path="scripts/scheduler.py",
        old="        job.success_date = today",
        new='        job.success_date = ""',
        test="tests/test_scheduler.py::test_success_clears_retry_state",
    ),
    Probe(
        # Cron lines are the schedule; catch-up must replay them in order.
        label="catch-up replays jobs in schedule order",
        path="scripts/scheduler.py",
        old="    jobs.sort(key=lambda job: (job.hour, job.minute))",
        new="    jobs.sort(key=lambda job: (job.hour, job.minute), reverse=True)",
        test="tests/test_scheduler.py::test_catch_up_runs_only_jobs_due_today_in_order",
    ),
    Probe(
        # A healthcheck that cannot go red is the silent-failure mode this
        # whole wrapper exists to prevent.
        label="healthcheck reports an overdue job",
        path="scripts/scheduler.py",
        old=(
            "    if failures:\n"
            '        print("unhealthy: overdue jobs without a success today", flush=True)\n'
            "        for failure in failures:\n"
            '            print(f"  {failure}", flush=True)\n'
            "        return 1\n"
            "    return 0"
        ),
        new=("    if failures:\n" "        return 0\n" "    return 0"),
        test="tests/test_scheduler.py::test_healthcheck_turns_red_for_an_overdue_job",
    ),
    Probe(
        # Two jobs writing the same data root is the corruption risk the lock
        # exists for; a busy lock must skip, not proceed.
        label="a busy lock makes run-job skip",
        path="scripts/scheduler.py",
        old=(
            "    lock = try_acquire_lock()\n"
            "    if lock is None:\n"
            '        log(f"job {name}: skipped, another job holds the lock", now=now)\n'
            "        return 0"
        ),
        new=(
            "    lock = try_acquire_lock()\n"
            "    if False:\n"
            '        log(f"job {name}: skipped, another job holds the lock", now=now)\n'
            "        return 0"
        ),
        test="tests/test_scheduler.py::test_run_job_lock_busy_skips_without_running",
    ),
    Probe(
        # A container whose local clock disagrees with the crontab timezone
        # runs every job eight hours early or late, and nothing else notices.
        label="verify-env rejects a local timezone mismatch",
        path="scripts/scheduler.py",
        old="    if local_offset != expected_offset:",
        new="    if False:",
        test="tests/test_scheduler.py::test_verify_env_rejects_a_timezone_mismatch",
    ),
    Probe(
        # Collection-only mode must never quietly schedule a Discord push.
        label="the collect crontab contains no push job",
        path="deploy/crontab.collect",
        old="30 4 * * * python -m scripts.scheduler run-job ai_news",
        new=(
            "30 4 * * * python -m scripts.scheduler run-job ai_news\n"
            "30 5 * * * python -m scripts.scheduler run-job push_early"
        ),
        test="tests/test_scheduler.py::test_collect_crontab_is_full_minus_push_jobs",
    ),
    Probe(
        # compose.yml takes precedence over docker-compose.yml, so an implicit
        # `docker compose down` in the dev CLI would stop the production stack.
        label="the dev CLI pins docker-compose.yml",
        path="scripts/cli.py",
        old='["docker", "compose", "-f", str(compose_file), "up", "-d", "freshrss"]',
        new='["docker", "compose", "up", "-d", "freshrss"]',
        test="tests/test_cli.py::test_service_commands_pin_the_dev_compose_file",
    ),
    Probe(
        # Docker healthchecks and `compose exec` do not inherit the
        # entrypoint's exports; without the installed-path lookup they read a
        # file that exists only in the repository, and every check fails.
        label="the crontab resolves from the installed image path",
        path="scripts/scheduler.py",
        old=(
            '    installed = INSTALLED_CRONTAB_DIR / f"crontab.{selected}"\n'
            "    if installed.is_file():\n"
            "        return installed"
        ),
        new=(
            '    installed = INSTALLED_CRONTAB_DIR / f"crontab.{selected}"\n'
            "    if False:\n"
            "        return installed"
        ),
        test="tests/test_scheduler.py::test_crontab_path_prefers_the_installed_copy",
    ),
    Probe(
        # The scheduler writes as UID 33; without the group-read policy the
        # MCP process (UID 10001) cannot read the new briefings.
        label="the scheduler inherits the publication group-read policy",
        path="compose.production.yml",
        old=(
            '      DAILYINFO_PUBLICATION_GROUP_READ: "1"\n'
            "      DAILYINFO_SCHEDULER_JOBS: ${DAILYINFO_SCHEDULER_JOBS:-full}"
        ),
        new="      DAILYINFO_SCHEDULER_JOBS: ${DAILYINFO_SCHEDULER_JOBS:-full}",
        test=(
            "tests/test_deployment_config.py"
            "::test_scheduler_inherits_the_collector_permission_environment"
        ),
    ),
    Probe(
        # Collection jobs are fed by network parsers; they must not inherit
        # the bot token that the push jobs need.
        label="collection children lose the Discord credentials",
        path="scripts/scheduler.py",
        old="    if not spec.push_only:",
        new="    if False:",
        test=(
            "tests/test_scheduler.py"
            "::test_collection_children_do_not_see_discord_credentials"
        ),
    ),
    Probe(
        # An unwritable data root must not turn every 15-minute sweep into
        # another execution attempt.
        label="run-job refuses to execute when state cannot be written",
        path="scripts/scheduler.py",
        old=(
            "        except SchedulerConfigError as exc:\n"
            '            log(f"job {name}: refusing to run, state is not writable: {exc}", now=now)\n'
            "            return EXIT_STATE_UNWRITABLE"
        ),
        new=(
            "        except SchedulerConfigError as exc:\n"
            '            log(f"job {name}: refusing to run, state is not writable: {exc}", now=now)'
        ),
        test="tests/test_scheduler.py::test_run_job_refuses_when_state_cannot_be_written",
    ),
    Probe(
        # A long sweep must not stamp later jobs with the sweep start time.
        label="catch-up records each job's actual start time",
        path="scripts/scheduler.py",
        old="        run_job(job.name, now=clock(), runner=runner)",
        new="        run_job(job.name, now=sweep_now, runner=runner)",
        test="tests/test_scheduler.py::test_catch_up_records_the_actual_run_time",
    ),
    Probe(
        # Attempts from yesterday must not consume today's budget.
        label="the attempt budget resets on a new day",
        path="scripts/scheduler.py",
        old="        if job.last_attempt_date != today:",
        new="        if False:",
        test="tests/test_scheduler.py::test_day_rollover_resets_the_attempt_budget",
    ),
    Probe(
        # A restart must give catch-up a bounded window instead of turning
        # every pre-restart job red immediately.
        label="healthcheck grants a bounded restart window",
        path="scripts/scheduler.py",
        old="        if is_today and last_started_at is not None:",
        new="        if False:",
        test="tests/test_scheduler.py::test_healthcheck_grants_a_bounded_restart_window",
    ),
    Probe(
        # Compose auto-loads .env; the dev file must not read the production
        # data-root variable.
        label="the dev compose uses a separate data-root variable",
        path="docker-compose.yml",
        old="${DAILYINFO_DEV_DATA_ROOT:-~/.myagentdata/dailyinfo-dev}",
        new="${DAILYINFO_DATA_ROOT:-~/.myagentdata/dailyinfo-dev}",
        test="tests/test_deployment_config.py::test_legacy_compose_is_dev_scoped",
    ),
    Probe(
        # A configured filter that is never applied would let the school-news
        # noise back into the notices digest; the parser test pins the drop.
        label="configured keyword filters actually drop non-matching items",
        path="scripts/datasource.py",
        old="        items = self._apply_keyword_filter(items)",
        new="        items = items",
        test=(
            "tests/test_datasource_scrape.py"
            "::test_dlut_gs_parses_notices_and_applies_keyword_filter"
        ),
    ),
    Probe(
        # Funding must run by default, or the whole feature stays dark.
        label="pipeline 7 is registered and runs by default",
        path="scripts/run_pipelines.py",
        old="    7: run_pipeline_funding,",
        new="    7: run_pipeline_conference,",
        test="tests/test_run_pipelines.py::test_pipeline_registry_includes_funding",
    ),
    Probe(
        # Discord is deliberately not a funding sink.
        label="funding never becomes a Discord push category",
        path="scripts/push_to_discord.py",
        old=(
            'DAILY_CATEGORIES = ["papers", "ai_news", "code", '
            '"resource", "arxiv", "conference"]'
        ),
        new=(
            'DAILY_CATEGORIES = ["papers", "ai_news", "code", '
            '"resource", "arxiv", "conference", "funding"]'
        ),
        test="tests/test_cli.py::test_funding_is_not_a_discord_push_category",
    ),
    Probe(
        # Without the cap, one permanently unparseable page would be retried
        # on every run forever.
        label="failed extractions retry only up to the attempt limit",
        path="scripts/funding_ledger.py",
        old='if status == "ok" or attempts >= MAX_EXTRACT_ATTEMPTS:',
        new='if status == "ok":',
        test="tests/test_funding_ledger.py::test_retry_stops_after_the_attempt_limit",
    ),
    Probe(
        # Two shared locks would both succeed and the read-modify-write would
        # interleave.
        label="the ledger lock is exclusive",
        path="scripts/funding_ledger.py",
        old="fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)",
        new="fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)",
        test="tests/test_funding_ledger.py::test_the_ledger_lock_blocks_a_second_writer",
    ),
    Probe(
        label="a zero-result streak raises the source-health warning",
        path="scripts/funding_health.py",
        old="if isinstance(days, int) and days >= threshold:",
        new="if False:",
        test=(
            "tests/test_funding_health.py"
            "::test_three_consecutive_zero_days_raise_a_warning"
        ),
    ),
    Probe(
        # Appending the full render would duplicate every existing notice.
        label="a same-day rerun appends only new notice lines",
        path="scripts/funding_pipeline.py",
        old="if url in wanted",
        new="if True",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_same_day_rerun_renders_only_the_new_notice_lines"
        ),
    ),
    Probe(
        label="failed notices are re-queued for extraction",
        path="scripts/funding_pipeline.py",
        old='if item["url"] not in ledger or needs_extraction(ledger[item["url"]])',
        new='if item["url"] not in ledger',
        test=(
            "tests/test_funding_pipeline.py"
            "::test_failed_notices_are_retried_by_the_pipeline"
        ),
    ),
    Probe(
        label="dlut_scidep is migrated into funding",
        path="config/packs/institution-dlut.json",
        old='"category": "funding",',
        new='"category": "resource",',
        test="tests/test_pack_migration.py::test_dlut_scidep_moves_into_the_funding_pipeline",
    ),
    Probe(
        label="funding is a canonical category",
        path="scripts/publication/models.py",
        old=(
            "CANONICAL_CATEGORIES = (\n"
            '    "papers",\n'
            '    "ai_news",\n'
            '    "code",\n'
            '    "resource",\n'
            '    "arxiv",\n'
            '    "funding",\n'
            '    "conference",\n'
            ")"
        ),
        new=(
            "CANONICAL_CATEGORIES = (\n"
            '    "papers",\n'
            '    "ai_news",\n'
            '    "code",\n'
            '    "resource",\n'
            '    "arxiv",\n'
            '    "conference",\n'
            ")"
        ),
        test=(
            "tests/test_publication.py"
            "::test_funding_briefing_finalizes_as_a_canonical_category"
        ),
    ),
    Probe(
        label="conference is a canonical category",
        path="scripts/publication/models.py",
        old=(
            "CANONICAL_CATEGORIES = (\n"
            '    "papers",\n'
            '    "ai_news",\n'
            '    "code",\n'
            '    "resource",\n'
            '    "arxiv",\n'
            '    "funding",\n'
            '    "conference",\n'
            ")"
        ),
        new=(
            "CANONICAL_CATEGORIES = (\n"
            '    "papers",\n'
            '    "ai_news",\n'
            '    "code",\n'
            '    "resource",\n'
            '    "arxiv",\n'
            '    "funding",\n'
            ")"
        ),
        test=(
            "tests/test_publication.py"
            "::test_conference_briefing_finalizes_as_a_canonical_category"
        ),
    ),
    Probe(
        label="the funding MCP tool is generated-mode only",
        path="scripts/mcp_server.py",
        old='if queries.visibility == "generated" and queries.funding_dir is not None:',
        new="if queries.funding_dir is not None:",
        test=(
            "tests/test_mcp_server.py"
            "::test_delivered_mode_does_not_expose_the_funding_tool"
        ),
    ),
    Probe(
        # The anti-fabrication anchor is what stops an invented date from
        # becoming a deadline.
        label="a deadline absent from the body is rejected",
        path="scripts/funding_notice.py",
        old="if not isinstance(body, str) or not _date_appears_in_body(deadline, body):",
        new="if False:",
        test="tests/test_funding_notice.py::test_a_date_absent_from_the_body_is_rejected",
    ),
    Probe(
        label="a fabricated ISO date in the summary is rejected",
        path="scripts/funding_notice.py",
        old="if _valid_date(iso) and not _date_appears_in_body(iso, body):",
        new="if False:",
        test=(
            "tests/test_funding_notice.py"
            "::test_a_fabricated_iso_date_in_the_summary_is_dropped"
        ),
    ),
    Probe(
        # Starting over on a corrupt ledger would re-call the model for every
        # notice and lose first_seen.
        label="a corrupt ledger fails closed",
        path="scripts/funding_ledger.py",
        old='raise LedgerError(f"{target}: cannot read funding ledger: {exc}") from exc',
        new="return {}",
        test="tests/test_funding_ledger.py::test_a_corrupt_ledger_raises_naming_the_path",
    ),
    Probe(
        label="a failed retry never erases a known deadline",
        path="scripts/funding_ledger.py",
        old='if previous.get("deadline") and not merged.get("deadline"):',
        new="if False:",
        test=(
            "tests/test_funding_ledger.py"
            "::test_a_failed_extraction_does_not_erase_a_known_deadline"
        ),
    ),
    Probe(
        label="extraction is capped per run",
        path="scripts/funding_pipeline.py",
        old="][:max_extractions]",
        new="]",
        test="tests/test_funding_pipeline.py::test_extraction_is_capped_per_run",
    ),
    Probe(
        # mkstemp's 0600 would make the ledger unreadable by the MCP user.
        label="the funding ledger is group-readable for the MCP",
        path="scripts/funding_ledger.py",
        old="os.chmod(temp, 0o640)",
        new="os.chmod(temp, 0o600)  # mutated",
        test=(
            "tests/test_funding_ledger.py"
            "::test_a_saved_ledger_is_group_readable_for_the_mcp"
        ),
    ),
    Probe(
        label="repeated fetch failures surface in the briefing",
        path="scripts/funding_health.py",
        old="if isinstance(count, int) and count >= threshold:",
        new="if False:",
        test=(
            "tests/test_funding_health.py"
            "::test_repeated_fetch_failures_raise_a_warning"
        ),
    ),
    Probe(
        # A whole-page fallback would let navigation dates anchor a deadline.
        label="detail fetch fails closed without the article container",
        path="scripts/datasource.py",
        old="if start is None:",
        new="if False:",
        test=(
            "tests/test_datasource_utils.py"
            "::test_fetch_detail_text_refuses_a_page_without_the_article_container"
        ),
    ),
    Probe(
        label="the configured funding prompt template is used",
        path="scripts/funding_notice.py",
        old='if isinstance(template, str) and "{content}" in template:',
        new="if False:",
        test="tests/test_funding_notice.py::test_a_configured_template_is_used_when_supplied",
    ),
    Probe(
        label="health entries for unsubscribed sources are pruned",
        path="scripts/run_pipelines.py",
        old="health = {name: entry for name, entry in health.items() if name in active}",
        new="health = health",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_run_pipeline_funding_writes_the_briefing_and_a_canonical_run"
        ),
    ),
    Probe(
        label="a dead FreshRSS database counts as a source failure",
        path="scripts/run_pipelines.py",
        old=(
            "        for source in rss_sources:\n"
            '            health = record_failure(health, str(source.get("name") or "?"), DATE)'
        ),
        new="        for source in rss_sources:\n            health = health",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_opening_the_fresh_rss_db_records_a_source_failure"
        ),
    ),
    Probe(
        label="a detail-fetch failure consumes the retry budget",
        path="scripts/funding_pipeline.py",
        old="if detail_failures:",
        new="if False:",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_a_detail_fetch_failure_is_marked_for_retry"
        ),
    ),
    Probe(
        label="a fetch failure resets the zero-result streak",
        path="scripts/funding_health.py",
        old='        **entry,\n        "consecutive_zero_days": 0,',
        new='        **entry,\n        "consecutive_zero_days": entry.get("consecutive_zero_days", 0),',
        test=(
            "tests/test_funding_health.py"
            "::test_a_failure_resets_the_zero_result_streak"
        ),
    ),
    Probe(
        # Without CommonMark hard breaks the web renderer folds a notice into
        # one long line.
        label="funding notice lines use markdown hard breaks",
        path="scripts/funding_ledger.py",
        old='return "  \\n".join(lines)',
        new='return "\\n".join(lines)',
        test=(
            "tests/test_funding_ledger.py"
            "::test_rendered_notices_keep_their_lines_on_the_web"
        ),
    ),
    Probe(
        # FreshRSS 1.30 refuses to resolve private hosts unless allowlisted, so
        # an empty allowlist makes every compose-network funding feed yield
        # zero items while the run still reports success.
        label="FreshRSS allowlists the compose-network RSSHub host",
        path="compose.production.yml",
        old='      INTERNAL_HOST_ALLOWLIST: "rsshub:1200"',
        new='      INTERNAL_HOST_ALLOWLIST: ""',
        test=(
            "tests/test_deployment_config.py"
            "::test_freshrss_allowlists_every_internal_feed_host"
        ),
    ),
    Probe(
        # git's default whitespace lint rejects the two trailing spaces that
        # CommonMark uses for hard breaks; without the override every funding
        # Web publication fails and rolls back.
        label="Web publishing keeps Markdown hard breaks past git's lint",
        path="scripts/publication/web.py",
        old='GIT_WHITESPACE_ARGS = ("-c", "core.whitespace=-trailing-space")',
        new="GIT_WHITESPACE_ARGS = ()",
        test=(
            "tests/test_publication_web.py"
            "::test_web_publish_allows_markdown_hard_line_breaks"
        ),
    ),
    Probe(
        # Reasoning tokens are billed against max_tokens: the former 1200
        # budget was consumed before any output on long notices.
        label="notice extraction asks for the 64k completion budget",
        path="scripts/funding_notice.py",
        old="NOTICE_EXTRACTION_MAX_TOKENS = 64000",
        new="NOTICE_EXTRACTION_MAX_TOKENS = 1200",
        test=(
            "tests/test_funding_notice.py"
            "::test_extract_passes_the_generous_budget_with_a_model"
        ),
    ),
    Probe(
        # A default budget let a new caller silently inherit 1200 tokens and
        # spend them on reasoning before emitting any content.
        label="call_ai refuses to run without an explicit token budget",
        path="scripts/run_pipelines.py",
        old="    *,\n    max_tokens: int,\n    fallback_model: str | None = None,",
        new="    *,\n    max_tokens: int = 1200,\n    fallback_model: str | None = None,",
        test="tests/test_run_pipelines.py::test_call_ai_requires_max_tokens",
    ),
    Probe(
        # A plain gap let the aside SSO <a> absorb the first notice's date and
        # title, keying a real notice by the login URL.
        label="the scidep list regex cannot cross an anchor",
        path="scripts/datasource.py",
        old=r'_SAME_ANCHOR_GAP = r"(?:(?!</a>)[\s\S])*?"',
        new=r'_SAME_ANCHOR_GAP = r"[\s\S]*?"',
        test=(
            "tests/test_datasource_scrape.py"
            "::test_dlut_scidep_parses_notice_links_without_nav_links"
        ),
    ),
    Probe(
        # The title gap must stay inside the anchor too: a date-only anchor
        # must not borrow the next notice's title.
        label="the scidep title gap cannot cross an anchor",
        path="scripts/datasource.py",
        old=r'_SAME_ANCHOR_GAP = r"(?:(?!</a>)[\s\S])*?"',
        new=r'_SAME_ANCHOR_GAP = r"[\s\S]*?"',
        test=(
            "tests/test_datasource_scrape.py"
            "::test_dlut_scidep_does_not_pair_a_date_only_anchor_with_a_later_title"
        ),
    ),
    Probe(
        # A login URL must never become a ledger key, even if a parser pairs
        # it with a real notice title.
        label="a login URL never enters the funding ledger",
        path="scripts/funding_pipeline.py",
        old="        if is_login_url(canonical):\n            continue\n",
        new="",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_a_login_url_never_enters_the_ledger"
        ),
    ),
    Probe(
        # Existing bad records must be cleaned up on the next run, not render a
        # dead 原文 link forever.
        label="login records are dropped from the funding ledger",
        path="scripts/funding_pipeline.py",
        old="    ledger, dropped_login_urls = drop_login_records(ledger)",
        new="    ledger, dropped_login_urls = ledger, ()",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_login_records_are_dropped_from_the_ledger"
        ),
    ),
    Probe(
        # A detail page that redirects to SSO must be diagnosed as a login
        # page, not as a missing #vsb_content container.
        label="a login redirect is diagnosed distinctly",
        path="scripts/datasource.py",
        old=(
            "    final_url = resp.url or url\n"
            "    if is_login_url(final_url):\n"
            '        raise ValueError("detail page is a login page; cannot read the notice body")\n'
        ),
        new="    final_url = resp.url or url\n",
        test="tests/test_datasource_utils.py::test_fetch_detail_text_rejects_a_login_page",
    ),
    Probe(
        # Fetching a login page wastes a request and logs a WARN every run;
        # the item is never a notice.
        label="a login link is skipped before the detail fetch",
        path="scripts/run_pipelines.py",
        old=(
            "        if is_login_url(canonical_url):\n"
            "            # A nav link paired with a notice title: never fetch the login\n"
            "            # page, and let collect_items keep it out of the ledger.\n"
            "            log(f\"    skipped login link: {one_line(item.url, '')}\")\n"
            "            continue\n"
        ),
        new="",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_a_login_link_is_skipped_before_the_detail_fetch"
        ),
    ),
    Probe(
        # `/cas/login;jsessionid=...` and `/cas/login/step2` are the same
        # login endpoint as `/cas/login`.
        label="CAS login URL variants are recognised",
        path="scripts/url_guards.py",
        old='    return re.search(r"/cas/login(?:[/;]|$)", path) is not None',
        new='    return path.rstrip("/").endswith("/cas/login")',
        test="tests/test_url_guards.py::test_detects_cas_login_path_variants",
    ),
    Probe(
        # A second publish process must wait before touching delivery state;
        # without the run lock it records a competing failure.
        label="a publish run takes the run-level lock",
        path="scripts/publish_to_web.py",
        old="        with publisher.run_lock():",
        new="        if True:",
        test=(
            "tests/test_publication_web.py"
            "::test_publish_script_does_not_touch_delivery_when_another_run_holds_the_lock"
        ),
    ),
    Probe(
        # The run lock waits instead of failing fast; a zero-budget check would
        # make a manual re-publish fail while the scheduled run is active.
        label="the run lock waits for a bounded time",
        path="scripts/publication/web.py",
        old="                if self.timeout <= 0 or time.monotonic() >= deadline:",
        new="                if True:",
        test=(
            "tests/test_publication_web.py"
            "::test_publish_script_waits_then_publishes_after_the_lock_is_released"
        ),
    ),
    Probe(
        label="a bare sso host is a login host",
        path="scripts/url_guards.py",
        old='    if host == "sso" or host.startswith("sso."):',
        new='    if host.startswith("sso."):',
        test="tests/test_url_guards.py::test_detects_a_bare_sso_host",
    ),
    Probe(
        label="an unparsable URL is not a login URL",
        path="scripts/url_guards.py",
        old="    except ValueError:\n        return False",
        new="    except ValueError:\n        return True",
        test=(
            "tests/test_url_guards.py"
            "::test_invalid_or_non_string_values_are_not_login_urls"
        ),
    ),
    Probe(
        label="the run lock timeout must be positive",
        path="scripts/publication/web.py",
        old="            or self.run_lock_timeout_seconds <= 0",
        new="            or False",
        test=(
            "tests/test_publication_web.py"
            "::test_web_config_rejects_a_non_positive_run_lock_timeout"
        ),
    ),
    Probe(
        label="a re-list failure exits without a traceback",
        path="scripts/publish_to_web.py",
        old=(
            "    except Exception as exc:\n"
            "        print(\n"
            '            "Web publication failed (no delivery state was written): "\n'
        ),
        new=(
            "    except RuntimeError as exc:\n"
            "        print(\n"
            '            "Web publication failed (no delivery state was written): "\n'
        ),
        test=(
            "tests/test_publication_web.py"
            "::test_publish_script_reports_a_relist_failure_without_a_traceback"
        ),
    ),
    Probe(
        # Closing the descriptor releases the lock anyway; an unlock error must
        # not make the outer handler claim no delivery state was written.
        label="releasing the publish lock is best effort",
        path="scripts/publication/web.py",
        old=(
            "        try:\n"
            "            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)\n"
            "        except OSError:\n"
        ),
        new=(
            "        try:\n"
            "            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)\n"
            "        except ValueError:\n"
        ),
        test="tests/test_publication_web.py::test_publish_lock_release_is_best_effort",
    ),
    Probe(
        # Undated notices have no deadline; without the publish-date clock the
        # daily re-render replays month-old guides as current forever.
        label="an undated notice ages out by its publish date",
        path="scripts/funding_ledger.py",
        old="        and not is_stale_undated(record, today)\n",
        new="",
        test=(
            "tests/test_funding_ledger.py"
            "::test_an_undated_notice_older_than_the_aging_window_stops_rendering"
        ),
    ),
    Probe(
        # A dated notice is judged by its deadline alone; ageing it by publish
        # date would drop a 2027 deadline announced months in advance.
        label="a dated notice is not aged by its publish date",
        path="scripts/funding_ledger.py",
        old="    if _deadline_date(record) is not None:\n        return False\n",
        new="    if False:\n        return False\n",
        test=(
            "tests/test_funding_ledger.py"
            "::test_a_dated_notice_is_not_aged_out_by_its_publish_date"
        ),
    ),
    Probe(
        # A failed or skipped extraction never learned the deadline; ageing it
        # would silently hide a notice that needs a human to check the source.
        label="an unread notice is not aged out",
        path="scripts/funding_ledger.py",
        old='    if record.get("extract_status", "ok") != "ok":\n        return False\n',
        new="",
        test=("tests/test_funding_ledger.py::test_an_unread_notice_is_not_aged_out"),
    ),
    Probe(
        # Legacy rows predate the published field; first_seen is the fallback.
        label="undated ageing falls back to first_seen",
        path="scripts/funding_ledger.py",
        old='    for raw in (record.get("published"), record.get("first_seen")):',
        new='    for raw in (record.get("published"),):',
        test=(
            "tests/test_funding_ledger.py"
            "::test_the_aging_window_falls_back_to_first_seen"
        ),
    ),
    Probe(
        # The date has to enter the ledger or the clock has nothing to read.
        label="collect stores the source publish date",
        path="scripts/funding_ledger.py",
        old='        if published is not None:\n            entry["published"] = published\n',
        new='        if False:\n            entry["published"] = published\n',
        test=(
            "tests/test_funding_ledger.py::test_collect_records_the_source_publish_date"
        ),
    ),
    Probe(
        # Existing rows are still in the feed; their date must be filled without
        # spending another model call.
        label="an existing record gets its publish date backfilled",
        path="scripts/funding_pipeline.py",
        old="    ledger = funding_ledger.backfill_published(ledger, prepared)\n",
        new="",
        test=(
            "tests/test_funding_pipeline.py"
            "::test_collect_items_backfills_published_without_calling_the_model"
        ),
    ),
    Probe(
        # The MCP default must not list stale undated notices; the digest reads
        # this endpoint with defaults.
        label="the MCP hides stale undated notices by default",
        path="scripts/mcp_queries.py",
        old=(
            "            if (\n"
            "                days_left is None\n"
            "                and is_stale_undated(record, today)\n"
            "                and not include_expired\n"
            "            ):\n"
            "                continue\n"
        ),
        new="            if False:\n                continue\n",
        test=(
            "tests/test_mcp_readonly.py"
            "::test_a_stale_undated_notice_is_hidden_unless_expired_are_requested"
        ),
    ),
    Probe(
        label="duplicate oral/poster events collapse into one paper",
        path="scripts/conference_program.py",
        old="        grouped.setdefault(find(index), []).append(entry)",
        new="        grouped.setdefault(index, []).append(entry)",
        test=(
            "tests/test_conference_program.py"
            "::test_normalize_program_filters_track_and_decision_then_dedupes_oral_poster"
        ),
    ),
    Probe(
        label="missing paper_url rows still merge by their uid",
        path="scripts/conference_program.py",
        old='        if entry["uid"]:',
        new="        if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_missing_paper_url_merges_by_uid_with_its_poster_row"
        ),
    ),
    Probe(
        label="conflicting duplicate topics prefer the row matching the presentation",
        path="scripts/conference_program.py",
        old="                0 if candidate[0] == chosen_presentation else 1,",
        new="                0 if candidate[0] != chosen_presentation else 1,",
        test=(
            "tests/test_conference_program.py"
            "::test_conflicting_duplicate_topics_resolve_to_the_oral_event_row"
        ),
    ),
    Probe(
        label="an author's share splits across all of their institutions",
        path="scripts/conference_institutions.py",
        old="            share = Fraction(1, author_count * len(names))",
        new="            share = Fraction(1, author_count)",
        test=(
            "tests/test_conference_institutions.py"
            "::test_paper_shares_split_by_author_and_institution_and_track_unknown"
        ),
    ),
    Probe(
        label="conference MCP lists exclude unmapped raw institutions by default",
        path="scripts/mcp_queries.py",
        old="                params = [snapshot_id, 1 if unmapped else 0]",
        new="                params = [snapshot_id, 0 if unmapped else 1]",
        test=(
            "tests/test_mcp_readonly.py"
            "::test_conference_queries_institutions_fields_and_paper_search"
        ),
    ),
    Probe(
        label="default conference selection follows the event timeline",
        path="scripts/conference_selection.py",
        old="    return max(ranked, key=lambda item: (item[2], item[3]))[1]",
        new="    return min(ranked, key=lambda item: (item[2], item[3]))[1]",
        test=(
            "tests/test_conference_selection.py"
            "::test_latest_conference_follows_event_timeline_not_snapshot_recency"
        ),
    ),
    Probe(
        label="changed conference content voids the web delivery record",
        path="scripts/conference_stats.py",
        old='                    DeliveryStateStore().void(briefing_id, "web")',
        new="                    pass",
        test=(
            "tests/test_conference_stats.py"
            "::test_publish_conference_briefing_builds_bundle_and_voids_only_web"
        ),
    ),
    Probe(
        label="accepted conference records without a forum id are rejected",
        path="scripts/conference_program.py",
        old=(
            "        if not forum_id and not uid:\n"
            '            raise ProgramFeedError("accepted record is missing forum id")\n'
        ),
        new=(
            "        if not forum_id and not uid:\n"
            '            raise ProgramFeedError("accepted record has no identity")\n'
        ),
        test=(
            "tests/test_conference_program.py"
            "::test_normalize_program_rejects_accepted_record_without_forum_identity"
        ),
    ),
    Probe(
        label="an unchanged rerun rewrites stale conference outputs",
        path="scripts/conference_stats.py",
        old="        manifest_snapshot.get(key) == snapshot.get(key)",
        new="        True",
        test=(
            "tests/test_conference_stats.py"
            "::test_unchanged_rerun_rewrites_exports_and_briefing_for_a_new_store_generation"
        ),
    ),
    Probe(
        label="a partial conference run publishes with every source config",
        path="scripts/conference_stats.py",
        old="            source_cfgs=all_source_cfgs,",
        new="            source_cfgs={item['name']: item for item, _ in plan},",
        test=(
            "tests/test_conference_stats.py"
            "::test_partial_source_force_does_not_republish_an_older_conference"
        ),
    ),
    Probe(
        label="direct curated alias hits are marked curated",
        path="scripts/conference_institutions.py",
        old="            return [ResolvedInstitution(canonical, False, True)]",
        new="            return [ResolvedInstitution(canonical, False, False)]",
        test=(
            "tests/test_conference_institutions.py"
            "::test_resolve_exact_case_whitespace_entity_and_alias"
        ),
    ),
    Probe(
        label="untrusted conference text is HTML-escaped in Markdown",
        path="scripts/conference_stats.py",
        old='    text = text.replace("&", "&amp;").replace("<", "&lt;")',
        new='    text = text.replace("&", "&amp;")',
        test=(
            "tests/test_conference_stats.py"
            "::test_untrusted_feed_text_is_not_live_html_or_markdown"
        ),
    ),
    Probe(
        label="CSV formula cells are neutralized",
        path="scripts/conference_stats.py",
        old='            return "\'" + value',
        new="            return value",
        test=(
            "tests/test_conference_stats.py"
            "::test_csv_cells_starting_with_formula_syntax_are_neutralized"
        ),
    ),
    Probe(
        label="a uid-only paper uses the uid as its identifier",
        path="scripts/conference_program.py",
        old="            paper_id = uids[0]",
        new="            paper_id = forum_ids[0]",
        test=(
            "tests/test_conference_program.py"
            "::test_uid_only_accepted_record_uses_the_uid_as_its_identifier"
        ),
    ),
    Probe(
        label="a uid collision across forum ids does not merge distinct papers",
        path="scripts/conference_program.py",
        old="        if len(distinct_forums) > 1:",
        new="        if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_same_uid_with_different_forum_ids_is_not_merged"
        ),
    ),
    Probe(
        label="unchanged reruns repair a stale mirror",
        path="scripts/conference_stats.py",
        old="                    if not _mirror_is_current(",
        new="                    if False and not _mirror_is_current(",
        test=(
            "tests/test_conference_stats.py"
            "::test_unchanged_rerun_repairs_a_stale_mirror"
        ),
    ),
    Probe(
        label="an already published conference fingerprint is not republished",
        path="scripts/conference_stats.py",
        old="        if published_entry is not None and featured_matches:",
        new="        if False:",
        test=(
            "tests/test_conference_stats.py"
            "::test_same_conference_content_on_later_snapshot_is_not_republished"
        ),
    ),
    Probe(
        label="a present paper_url without an id does not fall back to uid",
        path="scripts/conference_program.py",
        old="            if not forum_id:",
        new="            if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_present_paper_url_without_an_id_does_not_fall_back_to_uid"
        ),
    ),
    Probe(
        label="the pipeline passes all conference configs when publishing",
        path="scripts/run_pipelines.py",
        old="                publish_source_cfgs=all_conference_sources,",
        new="                publish_source_cfgs=stats_sources,",
        test=(
            "tests/test_run_pipelines.py"
            "::test_run_pipeline_conference_runs_stats_without_credentials"
        ),
    ),
    Probe(
        label="report text breaks autolink literal schemes",
        path="scripts/conference_stats.py",
        old='    text = text.replace("://", ":\\u200b//")',
        new='    text = text.replace("://", "://")',
        test=(
            "tests/test_conference_stats.py" "::test_cell_breaks_gfm_autolink_literals"
        ),
    ),
    Probe(
        label="overlong topic text is rejected",
        path="scripts/conference_program.py",
        old="            if len(topic) > MAX_FIELD_CHARS:",
        new="            if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_normalize_program_bounds_overlong_text_fields"
        ),
    ),
    Probe(
        label="the mirror copy reads one consistent source snapshot",
        path="scripts/conference_stats.py",
        old='            source_connection.execute("BEGIN")',
        new="            pass",
        test=(
            "tests/test_conference_stats.py"
            "::test_mirror_export_does_not_mix_snapshot_generations"
        ),
    ),
    Probe(
        label="exported CSV cells pass through formula neutralization",
        path="scripts/conference_stats.py",
        old="            writer.writerow([_csv_safe(row.get(column)) for column in columns])",
        new="            writer.writerow([row.get(column) for column in columns])",
        test=(
            "tests/test_conference_stats.py"
            "::test_export_neutralizes_formula_payloads_at_the_file_boundary"
        ),
    ),
    Probe(
        label="overlong uid values are rejected",
        path="scripts/conference_program.py",
        old="        if len(uid) > MAX_UID_CHARS:",
        new="        if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_normalize_program_bounds_identity_and_url_lengths"
        ),
    ),
    Probe(
        label="the mirror check notices group-read permission loss",
        path="scripts/conference_stats.py",
        old="            if not stat.S_IMODE(info.st_mode) & stat.S_IRGRP:",
        new="            if False:",
        test=(
            "tests/test_conference_stats.py"
            "::test_unchanged_rerun_self_heals_group_readable_mirror"
        ),
    ),
    Probe(
        label="report configuration is part of the conference content fingerprint",
        path="scripts/conference_stats.py",
        old='        "report": report_config,',
        new='        "report": {},',
        test=(
            "tests/test_conference_stats.py"
            "::test_report_config_change_without_force_republishes_new_render"
        ),
    ),
    Probe(
        label="unchanged reruns repair exports for every snapshot date",
        path="scripts/conference_stats.py",
        old="            if _export_is_current(export_dir, row):",
        new="            if True:",
        test=(
            "tests/test_conference_stats.py"
            "::test_unchanged_rerun_repairs_a_non_latest_missing_export"
        ),
    ),
    Probe(
        label="export freshness notices a lost group-read policy",
        path="scripts/conference_stats.py",
        old=(
            "                if (\n"
            "                    not stat.S_IMODE(info.st_mode) & stat.S_IRGRP\n"
            "                    or info.st_gid != directory_gid\n"
            "                ):\n"
            "                    return False\n"
        ),
        new="                if False:\n                    return False\n",
        test=(
            "tests/test_conference_stats.py"
            "::test_unchanged_rerun_self_heals_group_readable_exports"
        ),
    ),
    Probe(
        label="adversarial paths are neutralized before publication validation",
        path="scripts/conference_stats.py",
        old='    text = text.replace("/", "&#47;")',
        new="    text = text",
        test=(
            "tests/test_conference_stats.py"
            "::test_adversarial_feed_text_does_not_block_publication"
        ),
    ),
    Probe(
        label="overlong accepted decisions are rejected before presentation parsing",
        path="scripts/conference_program.py",
        old="        if len(decision) > MAX_DECISION_CHARS:",
        new="        if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_normalize_program_rejects_overlong_decision_and_author_name"
        ),
    ),
    Probe(
        label="the mirror check compares the archive column schema",
        path="scripts/conference_stats.py",
        old="                if mirror_columns != source_columns:",
        new="                if False:",
        test=(
            "tests/test_conference_stats.py"
            "::test_unchanged_rerun_repairs_a_changed_mirror_schema"
        ),
    ),
    Probe(
        label="conference overview bounds its field payload",
        path="scripts/mcp_queries.py",
        old='                        "LIMIT 200",',
        new='                        "LIMIT 1000",',
        test=(
            "tests/test_mcp_readonly.py"
            "::test_conference_overview_bounds_the_field_payload"
        ),
    ),
    Probe(
        label="non-ISO snapshot dates are rejected before any store write",
        path="scripts/conference_stats.py",
        old='    if not isinstance(value, str) or re.fullmatch(r"\\d{4}-\\d{2}-\\d{2}", value) is None:',
        new="    if False:",
        test=(
            "tests/test_conference_stats.py"
            "::test_non_iso_snapshot_date_is_rejected_before_any_write"
        ),
    ),
    Probe(
        label="conference field search folds Unicode case",
        path="scripts/mcp_queries.py",
        old="                        \"(casefold(f.field) LIKE ? ESCAPE '\\\\' \"",
        new="                        \"(lower(f.field) LIKE ? ESCAPE '\\\\' \"",
        test=(
            "tests/test_mcp_readonly.py"
            "::test_conference_field_query_is_unicode_case_insensitive"
        ),
    ),
    Probe(
        label="virtual event alias ids are not treated as paper identities",
        path="scripts/conference_program.py",
        old="            if _EVENT_ALIAS_FORUM_RE.fullmatch(forum_id):",
        new="            if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_virtual_event_alias_forum_id_merges_with_real_forum_and_keeps_real_url"
        ),
    ),
    Probe(
        label="duplicate metadata comes from the winning presentation row",
        path="scripts/conference_program.py",
        old="            if presentation == chosen_presentation",
        new="            if True",
        test=(
            "tests/test_conference_program.py"
            "::test_duplicate_event_rows_take_title_and_authors_from_winning_presentation"
        ),
    ),
    Probe(
        label="stats-only sources are excluded from review sync",
        path="scripts/run_pipelines.py",
        old='        if not source.get("stats_only")',
        new="        if True",
        test=(
            "tests/test_run_pipelines.py"
            "::test_conference_stats_sources_include_stats_only_and_respect_filter"
        ),
    ),
    Probe(
        label="stats-only sources still run when no review source is selected",
        path="scripts/run_pipelines.py",
        old="    if not sources and not stats_sources:",
        new="    if not sources:",
        test=(
            "tests/test_run_pipelines.py"
            "::test_run_pipeline_conference_runs_stats_only_sources_without_review_sync"
        ),
    ),
    Probe(
        label="legacy conference digest ignores stats-only sources",
        path="scripts/conference_digest.py",
        old='        and not source.get("stats_only")',
        new="        and True",
        test=(
            "tests/test_conference_digest.py"
            "::test_conference_digest_sources_exclude_stats_only_sources"
        ),
    ),
    Probe(
        label="conference paper search stays scoped to one snapshot",
        path="scripts/mcp_queries.py",
        old='                clauses = ["p.snapshot_id = ?"]',
        new="                clauses = []",
        test=(
            "tests/test_mcp_readonly.py"
            "::test_conference_queries_new_stats_sources_are_isolated_and_keep_defaults"
        ),
    ),
    Probe(
        label="an ambiguous uid collision with an alias row fails closed",
        path="scripts/conference_program.py",
        old='            if any(not accepted_rows[index]["forum_id"] for index in indices):',
        new="            if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_alias_row_with_a_duplicate_uid_fails_instead_of_becoming_a_phantom_paper"
        ),
    ),
    Probe(
        label="successful stats-only sources count toward the pipeline result",
        path="scripts/run_pipelines.py",
        old='            if source.get("stats_only")',
        new="            if False",
        test=(
            "tests/test_run_pipelines.py"
            "::test_main_exits_zero_for_a_successful_stats_only_conference_run"
        ),
    ),
    Probe(
        label="push source loading excludes stats-only sources",
        path="scripts/push_to_discord.py",
        old='            and not source.get("stats_only")',
        new="            and True",
        test=(
            "tests/test_push_to_discord.py"
            "::test_conference_push_sources_exclude_stats_only_sources"
        ),
    ),
    Probe(
        label="build_digests defensively ignores explicitly passed stats-only sources",
        path="scripts/conference_digest.py",
        old='    source_list = [source for source in source_list if not source.get("stats_only")]',
        new="    source_list = list(source_list)",
        test=(
            "tests/test_conference_digest.py"
            "::test_build_digests_excludes_stats_only_sources_even_when_passed_explicitly"
        ),
    ),
    Probe(
        label="alias-only records fail instead of becoming uid papers",
        path="scripts/conference_program.py",
        old='        if not forum_ids and any(entry.get("alias_forum") for entry in entries):',
        new="        if False:",
        test=(
            "tests/test_conference_program.py"
            "::test_alias_only_record_without_a_real_forum_fails"
        ),
    ),
    Probe(
        label="freshrss default container matches compose name",
        path="scripts/freshrss_cache.py",
        old='DEFAULT_FRESHRSS_CONTAINER = "dailyinfo-freshrss"',
        new='DEFAULT_FRESHRSS_CONTAINER = "dailyinfo_freshrss"',
        test=(
            "tests/test_freshrss_cache.py"
            "::test_default_freshrss_container_name_matches_compose"
        ),
    ),
    Probe(
        label="freshrss cache token matching keeps query strings",
        path="scripts/freshrss_cache.py",
        old='        tokens.append(f"{parsed.netloc}{parsed.path}?{parsed.query}")',
        new='        tokens.append(f"{parsed.netloc}{parsed.path}")',
        test=(
            "tests/test_freshrss_cache.py"
            "::test_find_cache_files_for_url_keeps_query_string_distinct"
        ),
    ),
    Probe(
        label="freshrss cache token matching checks leading boundary",
        path="scripts/freshrss_cache.py",
        old=(
            "            leading_ok = index == 0 or data[index - 1] not in _LEADING_BOUNDARY_CHARS"
        ),
        new="            leading_ok = True",
        test=(
            "tests/test_freshrss_cache.py"
            "::test_find_cache_files_for_url_does_not_match_hess_host_prefixes"
        ),
    ),
    Probe(
        label="freshrss spc inspection flags oversized ttl",
        path="scripts/freshrss_cache.py",
        old="                ttl_seconds is not None and ttl_seconds > max_cache_seconds",
        new="                False",
        test="tests/test_freshrss_cache.py::test_inspect_spc_cache_oversized_ttl",
    ),
    Probe(
        label="pipeline heals empty rss caches on zero items",
        path="scripts/run_pipelines.py",
        old=(
            "            healed = _maybe_heal_rss_cache(ds)\n"
            "            zero_days = record_zero_result(STATE_DIR, name, DATE)\n"
            "            if zero_days >= 2 and not healed:\n"
            "                log(\n"
            '                    f"  [WARN] {name}: {zero_days} consecutive days with 0 articles — "\n'
            '                    "FreshRSS cache may be stuck — "\n'
            '                    "run: dailyinfo cache-clear --refresh"\n'
            "                )"
        ),
        new=(
            "            healed = False\n"
            "            zero_days = record_zero_result(STATE_DIR, name, DATE)\n"
            "            if zero_days >= 2 and not healed:\n"
            "                log(\n"
            '                    f"  [WARN] {name}: {zero_days} consecutive days with 0 articles — "\n'
            '                    "FreshRSS cache may be stuck — "\n'
            '                    "run: dailyinfo cache-clear --refresh"\n'
            "                )"
        ),
        test=(
            "tests/test_run_pipelines.py"
            "::test_publication_empty_rss_heals_empty_spc_cache"
        ),
    ),
)


def _run_test(node: str) -> tuple[int, str]:
    """Run one test under a mutation; return its exit code and output.

    The output matters: pytest exits 4 for a test that no longer exists, and
    treating any non-zero exit as "the mutation turned it red" would report a
    probe as working when its test was renamed or deleted.
    """
    # A mutation can keep both the byte size and the mtime second unchanged
    # (e.g. swapping `==` for `!=`); a shared __pycache__ would then execute
    # stale bytecode and report a false healthy probe.  Compile into a fresh
    # cache prefix for each probe so the mutated source is always what runs.
    with tempfile.TemporaryDirectory(prefix="dailyinfo-probe-") as cache_dir:
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--tb=no", "-rf", node],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPYCACHEPREFIX": cache_dir},
        )
    return completed.returncode, completed.stdout + completed.stderr


def _working_tree_changes() -> str:
    """Modified tracked files, ignoring untracked ones.

    Only tracked files are edited here, and they are restored from their
    current content, so uncommitted work is preserved -- but a run killed
    mid-probe would leave the mutation sitting in it, which is worth refusing.
    Untracked files are never at risk, so they do not block.
    """
    return subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    ).stdout.strip()


def main() -> int:
    dirty = _working_tree_changes()
    if dirty:
        print("refusing to run: this script edits files and restores them,")
        print("and the working tree has uncommitted changes:\n")
        print(dirty)
        return 2

    failures: list[str] = []
    for probe in PROBES:
        target = REPO_ROOT / probe.path
        original = target.read_text(encoding="utf-8")
        found = original.count(probe.old)
        if found != 1:
            failures.append(
                f"{probe.label}: anchor occurs {found} times in {probe.path}, "
                "expected 1 -- the code moved, so the probe no longer tests it"
            )
            continue

        try:
            target.write_text(original.replace(probe.old, probe.new), encoding="utf-8")
            returncode, output = _run_test(probe.test)
        finally:
            target.write_text(original, encoding="utf-8")

        if returncode == 0 or not re.search(r"\b\d+ (failed|error)", output):
            failures.append(
                f"{probe.label}: {probe.test} did not fail under the mutation "
                f"(exit {returncode}): it either passed, or the test it names is "
                "gone"
            )
        else:
            print(f"ok    {probe.label}")

    if failures:
        print()
        for failure in failures:
            print(f"FAIL  {failure}")
        return 1

    print(f"\n{len(PROBES)} probes, each turned its test red")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
