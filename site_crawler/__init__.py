"""site_crawler: a cheap-first website crawler (urllib -> Jina -> Tavily) with people/email extraction.

Command line: `site-crawler --help`. How it is tuned and why: PLAYBOOK.md.

Public API (everything other code should need):

    # Types
    CrawlResult, DomainCrawl, DomainResult

    # Page helpers
    ABOUT_PATH_CANDIDATES, USER_AGENT
    is_bot_check, is_soft_404, is_viable_about, is_cdn_block
    parked_reason, placeholder_reason
    home_failure_reason, normalize_base, homepage_url, about_urls
    merge_homepage_about, cache_path, write_cache, read_cache, record_from_crawl

    # Status
    Status, StatusCategory, parse_dynamic, policy_key, category, is_terminal

    # Policy
    EngineStep, Policy, DEFAULT_POLICY, DEFAULT_ENGINES, load_policy,
    known_engines, validate_engines

    # Fail-fast: a misconfigured engine (bad key / no credits) aborts the run
    EngineConfigError, FATAL_HTTP_CODES, raise_if_misconfigured

    # Ledger
    Attempt, Ledger

    # Orchestrator + reporting
    enrich_batch, llm_failure_status, structured_failure_status,
    llm_output_status, make_run_id, LLM_FAILURE_SENTINELS, engine_report
"""

from site_crawler.core import (
    ABOUT_PATH_CANDIDATES,
    CDN_BLOCK_PATTERNS,
    DEFAULT_ENGINES,
    DEFAULT_POLICY,
    FATAL_HTTP_CODES,
    LLM_FAILURE_SENTINELS,
    PAGE_GROUPS,
    PARKED_PATTERNS,
    PLACEHOLDER_PATTERNS,
    USER_AGENT,
    Attempt,
    CrawlResult,
    DomainCrawl,
    DomainResult,
    EngineConfigError,
    EngineStep,
    Ledger,
    Policy,
    Status,
    StatusCategory,
    about_urls,
    cache_path,
    category,
    engine_report,
    enrich_batch,
    home_failure_reason,
    homepage_url,
    is_bot_check,
    is_cdn_block,
    is_soft_404,
    is_terminal,
    is_viable_about,
    known_engines,
    llm_failure_status,
    llm_output_status,
    load_policy,
    make_run_id,
    merge_homepage_about,
    normalize_base,
    parked_reason,
    parse_dynamic,
    people_groups_from,
    people_satisfied,
    placeholder_reason,
    policy_key,
    pooled_people,
    raise_if_misconfigured,
    read_cache,
    record_from_crawl,
    engine_format,
    structured_failure_status,
    validate_engines,
    write_cache,
)

__all__ = [
    "ABOUT_PATH_CANDIDATES",
    "CDN_BLOCK_PATTERNS",
    "DEFAULT_ENGINES",
    "DEFAULT_POLICY",
    "FATAL_HTTP_CODES",
    "LLM_FAILURE_SENTINELS",
    "PARKED_PATTERNS",
    "PLACEHOLDER_PATTERNS",
    "USER_AGENT",
    "Attempt",
    "CrawlResult",
    "DomainCrawl",
    "DomainResult",
    "EngineConfigError",
    "EngineStep",
    "Ledger",
    "Policy",
    "Status",
    "StatusCategory",
    "about_urls",
    "cache_path",
    "category",
    "engine_report",
    "enrich_batch",
    "home_failure_reason",
    "known_engines",
    "homepage_url",
    "is_bot_check",
    "is_cdn_block",
    "is_soft_404",
    "is_terminal",
    "is_viable_about",
    "llm_failure_status",
    "llm_output_status",
    "load_policy",
    "make_run_id",
    "merge_homepage_about",
    "normalize_base",
    "parked_reason",
    "parse_dynamic",
    "placeholder_reason",
    "policy_key",
    "raise_if_misconfigured",
    "read_cache",
    "record_from_crawl",
    "structured_failure_status",
    "validate_engines",
    "write_cache",
]

# The JSON page record — new cache format. `.md` on disk means an old text-only
# crawl; `.json` means we extracted from the HTML too. Both are read, neither migrates.
from site_crawler.page_record import (      # noqa: E402
    add_page, extract, merge_people, new_record, page_key, read_record,
    record_path, record_text, write_record,
)

__all__ += ["add_page", "extract", "merge_people", "new_record", "page_key",
            "read_record", "record_path", "record_text", "write_record",
            "engine_format", "PAGE_GROUPS", "people_groups_from", "people_satisfied",
            "pooled_people"]
