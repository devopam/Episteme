# SFT round 1: rehearsal fixes (design)

Status: approved by the owner 2026-12-19 ("this is an impediment ... do it and then
progress further"). Short design: a small change.

## Why

The Colab rehearsal (runbook 6.5, step 8, 2026-12-19) passed checks 1-6, 8 and 9.
Check 7 failed: the SFT run saved its adapter, but 4 of 8 checkpoint pushes to the Hub
failed and the run exited 1:

    ValueError: Invalid metadata in README.md.
    - "base_model.0" with value "data/sft_r1_rehearsal/runs/r1-rehearsal-0.6b-cpt-merged"
      is not valid. Use a model id from https://hf.co/models.

The SFT stage starts from `init_model`, the merged CPT model in a local folder. PEFT
copies the adapter's `base_model_name_or_path` (that local path) into each checkpoint
README, and the Hub refuses a local path as `base_model`. The RunPod runs (step 9) use
the same layout, so they fail the same way. This blocks step 9.

Steps 5 and 6 also found two data defects. They were cleaned by a one-off script for
round 1 (`tool_use_clean/`); the code must do it for the next rounds:

- DeepSeek writes `reasoning_content` on assistant turns. The Qwen3 template renders it
  as a `<think>` block, and with thinking off `make_turn_renderer` raises "not a prefix
  extension of the inference prompt".
- `strip_failed_attempts` keeps an assistant turn that had text when its failed
  `final_result` call goes. The text ("Let me revise ... per the validator feedback")
  is then a text-only turn before the last turn.

The export (check 8) works, with three minor defects: the GGUF files are named after
`init_model` (`r1-rehearsal-0.6b-cpt-merged.Q4_K_M.gguf`), an empty `gguf_gguf/` folder
stays, and `gguf/` keeps Unsloth's 1.2 GB staging copy of the weights.

## Goals

1. SFT checkpoint pushes succeed when `init_model` is a local folder.
2. Training data never renders reasoning text: `prepare_messages` drops `reasoning_content`.
3. `strip_failed_attempts` drops a turn that has no call left, text or not.
4. Export names the GGUF files after the Hub repository and leaves only the selected
   GGUF files in `gguf/`, with no `gguf_gguf/` folder.
5. Runbook and drift log record the rehearsal result and the Colab CLI route.

Non-goals: no change to the notebook checks, the configs, the round data on the Hub or
the export file list (the upload already sends only the listed files).

## Approaches (check 7)

- **A (picked): name the Hub base in the adapter config after loading.** When
  `init_model` is set, `load_model` sets each PEFT config's `base_model_name_or_path`
  to `base_model` (a Hub id). The README is valid, and pushes go through. Export
  already re-targets the adapter onto `init_model` (`retarget_adapter`), so the merge
  base is unchanged. Cost if wrong: an adapter folder loaded alone names the published
  base, not the CPT base; export and its docs already cover this.
- B: write a valid README into each checkpoint folder before the push. It depends on
  Trainer internals (`_push_from_checkpoint` order) and fights PEFT, which writes the
  README on each save.
- C: push the merged CPT model to the Hub and use its Hub id as `init_model`. It adds
  an upload of the full model per size and a new config value; more cost, same effect.

## Design

- `episteme.train.common`: a pure helper `name_hub_base(model, base_model) -> None` sets
  `base_model_name_or_path = base_model` on every config in `model.peft_config`, and sets
  the base model's `config._name_or_path` and the `name_or_path` of the base model and the
  PEFT tuner to `base_model` (PEFT reads these for the README `base_model` and its
  `base_model:adapter:` tag). `load_model` calls it after `get_peft_model` when
  `cfg.init_model` is set.
- `episteme.train.data.prepare_messages`: the copy drops the key `reasoning_content`
  from every message.
- `episteme.harness.qa.capture.strip_failed_attempts`: a turn whose calls all went is
  dropped with the messages that answer it, text or not. The docstring changes to match.
- `episteme.train.export.export`: each selected GGUF moves to
  `gguf/<repo name>.<QUANT>.gguf` (`<repo name>` is the part of `repo_id` after `/`,
  `<QUANT>` the quant in upper case, for example `episteme-qwen3-4b-r1.Q4_K_M.gguf`).
  After the move, every other file and folder in `gguf/` is removed, and the
  `<gguf>_gguf` sibling is removed.
- Docs: runbook 6.5 step 8 adds the Colab CLI route (owner-optional) and its Windows
  notes; drift log line for the fixes.

## Left to the builder

Test doubles for the PEFT model (a simple object with a `peft_config` dict) and for the
Unsloth GGUF output (files in a temp folder).

## Addendum (owner 2026-12-19): prune old checkpoint uploads on the Hub

The Colab check of this branch hit "Private storage limit reached" on the Hub. Each
checkpoint push replaces `last-checkpoint/`, but the Hub keeps every old version: the
CPT rehearsal repo held 95.7 GB (adapter files with the full embedding matrices, and
optimizer state). The round configs push every 30 minutes; the 4B and 1.7B CPT runs
would keep about 210 GB. The owner chose "prune old uploads" over a paid plan or fewer
pushes, and deleted the two rehearsal repos (98 GB freed).

- `episteme.train.common.prune_hub_history(repo_id, api=None) -> int`: lists the LFS
  files of the current `main` tree (`list_repo_tree(recursive=True)`, `RepoFile.lfs.sha256`)
  and all LFS files of the repo (`list_lfs_files`, `LFSFileInfo.file_oid`). It deletes the
  ones that the current tree does not use with
  `permanently_delete_lfs_files(..., rewrite_history=True)` and returns how many. When the
  current tree has no LFS file, it deletes nothing (a failed or empty listing must never
  delete everything).
- `track_pushes(trainer, on_idle=None)`: before it starts a new checkpoint push, it calls
  `on_idle()` when there is at least one tracked push and all of them are done. No prune
  runs while a push is in flight, because the in-flight push has uploaded files that no
  commit uses yet. An exception from `on_idle` is logged as a warning and does not stop
  training.
- CPT and SFT runs pass `on_idle` that prunes their repo, and prune once more after
  `push_manifest` (best effort, warning on failure). A new config field
  `prune_hub_history: bool = True` turns it off.
- Cost if wrong: old checkpoint revisions of the run repo cannot be downloaded (accepted:
  resume reads only `last-checkpoint`). A bug that deletes a current file breaks resume;
  the empty-tree guard and the in-flight rule protect against it.
