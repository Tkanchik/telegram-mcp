# Graph Report - telegram-mcp-completion-20261110  (2026-11-10)

## Corpus Check
- Corpus is ~31,245 words - fits in a single context window. You may not need a graph.

## Summary
- 689 nodes · 1966 edges · 37 communities (18 shown, 19 thin omitted)
- Extraction: 78% EXTRACTED · 22% INFERRED · 0% AMBIGUOUS · INFERRED: 436 edges (avg confidence: 0.92)
- Token cost: 0 input · 0 output

## Community Hubs (Navigation)
- Service and policy
- Shared types and imports
- Shared types and imports
- test workflows
- Personal Telegram adapter
- test media operations
- Local messaging release guide
- Native TDLib transport
- Bot API adapter
- test navigation actions
- Attachment safety tests
- Extended MCP tool contracts
- Shared types and imports
- MCP protocol tools
- Extended MCP tool contracts
- MCP protocol tools
- Persistent drafts and watches
- test local media service
- Deferred remote gateway
- Target system design
- build-tdlib
- Local messaging release guide
- Development decisions and history
- Development decisions and history
- Development decisions and history
- Development decisions and history
- Development decisions and history
- Initial implementation review
- Initial implementation review
- Attachment safety review
- Package and dependency metadata
- Product contracts and roadmap
- Product contracts and roadmap

## God Nodes (most connected - your core abstractions)
1. `TelegramError` - 175 edges
2. `Profile` - 76 edges
3. `TDAdapter` - 62 edges
4. `Service` - 56 edges
5. `Config` - 50 edges
6. `Message` - 46 edges
7. `invoke()` - 37 edges
8. `BotAdapter` - 36 edges
9. `build_server()` - 36 edges
10. `Page` - 34 edges

## Surprising Connections (you probably didn't know these)
- `test_navigation_denies_before_transport()` --uses--> `TelegramError`  [INFERRED]
  tests/test_navigation_actions.py → src/telegram_mcp/errors.py
- `test_reaction_requires_explicit_scope_before_transport()` --uses--> `TelegramError`  [INFERRED]
  tests/test_navigation_actions.py → src/telegram_mcp/errors.py
- `test_concurrent_commit_reserves_before_network_call()` --uses--> `TelegramError`  [INFERRED]
  tests/test_service.py → src/telegram_mcp/errors.py
- `chat()` --calls--> `Chat`  [INFERRED]
  tests/test_mcp.py → src/telegram_mcp/models.py
- `test_message_keeps_large_ids_as_strings()` --uses--> `Message`  [INFERRED]
  tests/test_config.py → src/telegram_mcp/models.py

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **Durable local workflows without automatic sending** — docs_local_0_2_drafts, docs_local_0_2_watches, readme_persistent_reservations [EXTRACTED 1.00]
- **Local explicit Telegram effects** — readme_preview_commit, docs_local_0_2_immutable_media, docs_local_0_2_reactions, docs_local_0_2_message_actions, readme_read_mark [EXTRACTED 1.00]
- **Proposed mobile access stack** — docs_remote_gateway_concept_http_gateway, docs_remote_gateway_concept_bearer_auth, docs_remote_gateway_concept_cloudflare_tunnel, docs_remote_gateway_concept_runit_host, docs_remote_gateway_concept_custom_gpt_actions [EXTRACTED 1.00]

## Communities (37 total, 19 thin omitted)

### Community 0 - "Service and policy"
Cohesion: 0.07
Nodes (12): TelegramError, Chat, bounded_text(), exact_id(), NavigationService, Service, Store, Adapter (+4 more)

### Community 1 - "Shared types and imports"
Cohesion: 0.06
Nodes (37): Login, td_parameters(), terminal_login(), Config, private_directory(), Profile, load_credentials(), _read() (+29 more)

### Community 2 - "Shared types and imports"
Cohesion: 0.09
Nodes (19): decode_cursor(), encode_cursor(), _matches_cursor_shape(), timestamp(), run_io(), api_error(), Page, Record (+11 more)

### Community 3 - "test workflows"
Cohesion: 0.06
Nodes (32): TD, test_policy_rejects_non_numeric_chat_ids(), test_secrets_are_loaded_only_from_environment(), make_service(), ReadClient, test_bot_read_mark_is_explicitly_unsupported(), test_commit_and_receipt_recheck_read_mark_permissions(), test_failed_mark_does_not_retry_with_same_or_new_key() (+24 more)

### Community 4 - "Personal Telegram adapter"
Cohesion: 0.08
Nodes (7): TDAdapter, Message, test_tdlib_pending_send_waits_for_final_message(), test_tdlib_unauthed_never_prompts_in_mcp(), Adapter, Adapter, edit()

### Community 5 - "test media operations"
Cohesion: 0.11
Nodes (26): _absolute(), copy_cached_file(), destination_file(), _parent(), cleanup_uploads(), discard_upload(), _mime(), _read_file() (+18 more)

### Community 6 - "Local messaging release guide"
Cohesion: 0.06
Nodes (37): Albums of 2–10 photo/video, documents or audio, Bot enumeration gaps return UNSUPPORTED_BY_MODE, Drafts persist without automatic deletion or MCP encryption, Persistent local text drafts and preview-only draft_commit, telegram_media_send immutable private file snapshots, Linked channel discussion requires independent group read permission, Documents, JPEG/PNG photos, MP4 video, MP3/M4A audio and OGG Opus/MP3/M4A voice, Previewed single-message forward, pin/unpin and single-choice polls (+29 more)

### Community 7 - "Native TDLib transport"
Cohesion: 0.09
Nodes (13): NativeTD, TDClient, Native, sent(), test_api_error_is_sanitized_and_has_retry_delay(), test_cancelled_close_finishes_receive_then_destroys_once(), destroy(), __init__() (+5 more)

### Community 8 - "Bot API adapter"
Cohesion: 0.12
Nodes (10): BotAdapter, test_bot_network_errors_do_not_leak_token(), test_bot_rate_limit_returns_retry_after(), test_bot_reply_uses_reply_parameters_and_normalizes(), handler(), test_bot_album_and_restrictions(), test_bot_closes_upload_files_on_transport_failure(), test_bot_download_is_bounded() (+2 more)

### Community 9 - "test navigation actions"
Cohesion: 0.09
Nodes (23): td(), TDClient, test_bot_actions_http_payloads(), test_bot_navigation_explicitly_unsupported(), test_bot_private_username_has_no_message_permalink(), test_forward_commit_retry_denies_revoked_source_even_after_preview_expiry(), test_forward_preview_fetches_source_and_receipt_keeps_source_scope(), test_invalid_actions_have_no_transport_effects() (+15 more)

### Community 10 - "Attachment safety tests"
Cohesion: 0.12
Nodes (18): FilesTD, make_service(), test_bot_download_uses_index_provenance(), test_cache_symlink_cannot_copy_arbitrary_local_file(), test_cancelled_download_removes_partial_destination(), waiting(), test_cli_status_checks_authorization_without_discovering_chats(), test_copy_runs_outside_event_loop_and_cancel_waits_for_cleanup() (+10 more)

### Community 11 - "Extended MCP tool contracts"
Cohesion: 0.14
Nodes (24): invoke(), register_extensions(), telegram_chat_members_list(), telegram_chat_resolve(), telegram_draft_commit(), telegram_draft_create(), telegram_draft_delete(), telegram_draft_list() (+16 more)

### Community 12 - "Shared types and imports"
Cohesion: 0.14
Nodes (10): ask(), library_available(), main(), parser(), run_interactive(), load_config(), test_load_config_resolves_relative_state_to_config_directory(), test_relative_tdlib_path_is_relative_to_config() (+2 more)

### Community 13 - "MCP protocol tools"
Cohesion: 0.10
Nodes (14): build_server(), telegram_attachment_download(), telegram_attachment_info(), telegram_chat_get(), telegram_chats_list(), telegram_message_get(), telegram_messages_list(), telegram_messages_search() (+6 more)

### Community 14 - "Extended MCP tool contracts"
Cohesion: 0.18
Nodes (20): chat_resource(), message_resource(), ChatInput, DraftIdInput, DraftInput, ForwardInput, MediaInput, MembersInput (+12 more)

### Community 15 - "MCP protocol tools"
Cohesion: 0.13
Nodes (7): AttachmentInput, CommitInput, DownloadInput, UploadInput, Input, PreviewInput, SearchInput

### Community 17 - "test local media service"
Cohesion: 0.21
Nodes (9): make_service(), MediaAdapter, test_album_receipt_covers_all_final_ids(), test_cancelled_snapshot_creation_does_not_leave_a_private_copy(), test_cleanup_retains_pending_snapshot_after_preview_expires(), test_media_preview_snapshots_bytes_and_commit_is_durable(), test_revoked_upload_root_blocks_existing_preview(), test_snapshot_tamper_prevents_network_and_does_not_reserve() (+1 more)

### Community 18 - "Deferred remote gateway"
Cohesion: 0.33
Nodes (6): Authenticated user-separated TLS remote transport with Origin checks and rate limits, GATEWAY_API_KEY Bearer authentication, Cloudflare Tunnel to loopback gateway, Mobile ChatGPT Custom GPT Actions/OpenAPI integration, FastAPI REST/OpenAPI gateway around existing Service, Void Linux/Gentoo always-on home host with runit

## Knowledge Gaps
- **38 isolated node(s):** `telegram-local-mcp`, `read_chats plus mark_read_chats checked at preview, commit and receipt retry`, `TDLib viewMessages(force_read=true) with saved message ID`, `Bot read-mark returns UNSUPPORTED_BY_MODE`, `Full Telegram MCP target architecture` (+33 more)
  These have ≤1 connection - possible missing edges. (Counts symbols only; 162 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **19 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `TelegramError` connect `Service and policy` to `Shared types and imports`, `Shared types and imports`, `test workflows`, `Personal Telegram adapter`, `test media operations`, `Native TDLib transport`, `Bot API adapter`, `test navigation actions`, `Attachment safety tests`, `Shared types and imports`, `MCP protocol tools`, `MCP protocol tools`, `Persistent drafts and watches`, `test local media service`?**
  _High betweenness centrality (0.327) - this node is a cross-community bridge._
- **Are the 87 inferred relationships involving `TelegramError` (e.g. with `BotAdapter` and `TDAdapter`) actually correct?**
  _`TelegramError` has 87 INFERRED edges - model-reasoned connections that need verification._
- **What connects `telegram-local-mcp`, `read_chats plus mark_read_chats checked at preview, commit and receipt retry`, `TDLib viewMessages(force_read=true) with saved message ID` to the rest of the system?**
  _38 weakly-connected nodes found - possible missing edges._
- **Should `Service and policy` be split into smaller, more focused modules?**
  _Cohesion score 0.07191780821917808 - nodes in this community are weakly interconnected._
- **Why does `build_server()` connect `MCP protocol tools` to `Service and policy`, `Shared types and imports`, `test workflows`, `Attachment safety tests`, `Extended MCP tool contracts`, `Shared types and imports`, `Extended MCP tool contracts`, `MCP protocol tools`?**
  _High betweenness centrality (0.090) - this node is a cross-community bridge._
- **Are the 63 inferred relationships involving `Profile` (e.g. with `BotAdapter` and `TDAdapter`) actually correct?**
  _`Profile` has 63 INFERRED edges - model-reasoned connections that need verification._
- **Should `Shared types and imports` be split into smaller, more focused modules?**
  _Cohesion score 0.06338028169014084 - nodes in this community are weakly interconnected._
## Provenance
Local messaging 0.2 snapshot, based on 9287516 and completed source changes on 2026-11-10. Tests: 182 passed; code lint clean and wheel verified separately. Graph source locations refer to the indexed source snapshot. No private config/state/native code indexed. Semantic extraction ran in the host session; actual token usage is not exposed by the delegation tool. Zero counters are placeholders, not a claim that extraction cost no tokens.

## Graph integrity limitations
198 raw edges have unresolved endpoints; 74 parallel relations collapse in the undirected graph; 3 raw self-loops. Graph traversal is a navigation aid, not exhaustive proof of dependencies. See GRAPH_HEALTH.txt.
