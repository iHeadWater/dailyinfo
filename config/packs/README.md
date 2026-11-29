# Source packs

Each file here is one **pack**: a group of sources a user can subscribe to as a
unit. `config/sources.json` keeps only the shared settings (`version`,
`defaults`, `prompt_templates`, `discord_channels`); the sources live here.

Contributing a source means adding or editing **one file in this directory** —
no shared list to conflict over.

## Pack file shape

```json
{
  "pack": "institution/dlut",
  "level": "institution",
  "disciplines": ["工学"],
  "sources": [
    {
      "name": "dlut_scidep",
      "display_name": "大连理工大学 - 科学技术研究院",
      "category": "resource",
      "type": "scrape",
      "url": "http://scidep.dlut.edu.cn/zytz.htm",
      "note": "what this source is and why it belongs in this pack",
      "verified_at": "2026-11-29"
    }
  ]
}
```

| Field | Rules |
|---|---|
| `pack` | Pack id. Slash for namespacing (`institution/dlut`); the **filename** uses a dash (`institution-dlut.json`) so files stay flat. The `pack` field is authoritative. |
| `level` | One of `general`, `industry`, `region`, `institution`. |
| `disciplines` | MOE 学科门类 names (`工学`, `理学`, `农学`, `医学`, …) or the literal `"all"` for an all-discipline source such as a national funding agency. |
| `note` | **Required per source.** What it is, in one line. |
| `verified_at` | **Required per source.** ISO date you last checked it actually works. |

Pack-level `level` / `disciplines` are inherited by each source unless the source
overrides them. Files must sit directly in this directory — nested folders are
rejected rather than silently skipped.

Every failure raises: a missing pack directory, an empty pack, a duplicate source
name, a duplicate pack id, a missing `note` / `verified_at`. A silently empty
source list looks exactly like a quiet day, which is the failure this design
exists to prevent.

## Subscribing

By default **every pack is enabled**. To narrow it, copy
`config/subscription.example.json` into your data root:

```
~/.myagentdata/dailyinfo/subscription.json
```

(`dev` / `staging` use `dailyinfo-dev` / `dailyinfo-staging`; `DAILYINFO_DATA_ROOT`
overrides the whole root. Point elsewhere with `DAILYINFO_SUBSCRIPTION`, as an env
var or a `.env` entry.)

```json
{
  "packs": ["journals", "institution/dlut"],
  "disciplines": ["工学"]
}
```

- **`packs`** — exact pack ids. Omit the key for all packs; `[]` enables nothing.
- **`disciplines`** — omit for no discipline filter. A pack declaring `"all"`
  always passes; otherwise its disciplines must intersect yours. `[]` keeps only
  `"all"` packs.

Two things this file does **not** do:

- It cannot override a source's own `enabled: false`. That is an independent gate.
- It has no keyword filter. Keyword-level subscription belongs to the delivery
  layer and needs a raw-item store; it is separate work.

A malformed file, an unknown key, or a misspelled pack id **raises** with the path
and the problem — it never quietly falls back to "all enabled".

## Ordering

`defaults.source_order` in `config/sources.json` fixes the order of the generated
source catalog, so splitting one list into files did not reshuffle it. It is a
display concern only: a source missing from that list is still loaded, appended
after the known ones.

## Rollback

Restoring a `config/sources.json` that carries a `sources` list switches every
consumer back to reading it verbatim — packs are ignored, no code change needed.