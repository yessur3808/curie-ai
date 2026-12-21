# TokenRail

A Rust and AppKit budget monitor for the right edge of the primary display on macOS 13 or later. It runs independently of Curie, with no Dock icon, provider credentials, polling service or web view.

## Start

Unzip the universal archive, move TokenRail.app to Applications and open it. The local build uses an ad hoc signature and has no Apple notarization. If macOS blocks it, you can build from source below.

Hover over the white dot halfway down the right edge. Hover over a ring for details. Click the ring or pin to keep the card open, then click again to unpin. The arrows below the third ring page through additional models. Click the gear or right-click the rail to open settings. **Quit TokenRail** is on the Sidebar tab.

- **Demo** reproduces the example readings from the recording. All prices and counts in Demo are illustrative.
- **Manual** lets you add a model under **Token costs**, then replace today's input and output counts or enter a direct amount under **Extra spend today**. Enter zero counts when that amount already pays for all the tokens.
- **Live feed** takes events from the bundled command below. Models appear with their first event. You can also add the exact model ID and set limits before the first event. Usage submitted while settings are open appears after closing the panel.

Click a row in **Token costs** to edit it. **Done** stages that edit. **Save changes** commits the settings. The close button cancels the current editor or discards unsaved settings. Removing a model and saving deletes its stored daily totals.

## Set budgets

All monetary values use the same currency. Changing the symbol between EUR and USD does no conversion. Configure each model's prices per million input, output, cache-read and cache-write tokens. The rates start at zero and apply retroactively to events without explicit charges. Figures are estimates. Extra fees, tiers, subscription quotas and discounts require explicit cost data.

A positive daily spend limit drives the percentage. With zero spend limit, the ring uses the daily token limit, initially 100,000. This works for free local models. For cost-only sources, set a spend limit to see a percentage. A full ring can show more than 100% and remaining funds stop at zero. Mixed token and currency budgets have no shared percentage.

Today uses local calendar days. The 7- and 30-day periods include today and multiply each daily limit by the period length. These are display limits and never interrupt model requests.

## Connect a client

Select **Live feed** and **Save changes**. In Terminal, set a shortcut for the current shell.

```sh
rail=/Applications/TokenRail.app/Contents/MacOS/tokenrail
"$rail" status
```

Pipe one completed JSON response per call to `record`. Pass an optional name to group multiple model IDs or supply a missing ID. Use `tap` in a pipeline to also forward the original response. It buffers one JSON document up to 16 MiB. For streaming APIs, send just the final usage object once. Replaying an event adds it again. No browser, subscription, or chat history is scanned automatically.

| Source | Accepted data |
| --- | --- |
| GPT, DeepSeek, Kimi, OpenAI-compatible gateways, LM Studio, llama.cpp, vLLM | Chat Completions or Responses usage, including cached input |
| Claude | Messages usage, including separate cache reads and writes |
| Gemini | GenerateContent usageMetadata, including cached content and thinking counts |
| Ollama | prompt_eval_count and eval_count |
| Devin | Cost deltas or daily ACU reports with the command below |
| Custom models | Generic input_tokens, output_tokens or cost |

For example, send an existing response or just its counters. The second and third examples add sample usage to the live ledger.

```sh
"$rail" record < response.json
echo '{"model":"local-qwen","input_tokens":1200,"output_tokens":260}' | "$rail" record
echo '{"cost":0.37}' | "$rail" record "Devin"
```

An explicit `cost` is the charge for that event and overrides token pricing for those tokens. A client that already knows the price can send both.

For a running local Ollama server with the example model installed, this pipeline records a real request while preserving the output.

```sh
curl -fsS http://localhost:11434/api/generate \
  -H 'Content-Type: application/json' \
  -d '{"model":"llama3.2","prompt":"Hello","stream":false}' | "$rail" tap
```

For [Devin Enterprise daily consumption](https://docs.devin.ai/api-reference/v3/consumption/organizations-consumption-daily), pass the price per ACU and the daily spending budget in the selected currency. Replace both example numbers with your own. The importer uses the report's billing dates (Unix seconds) and total ACUs across products. It replaces the supplied days in the last 30 days under **Devin · ACUs**. Keep one organization per ledger and avoid duplicating these amounts with cost events.

```sh
"$rail" devin 2.00 20.00 < consumption.json
```

The widget stores model IDs, rates, preferences and daily aggregates under `~/Library/Application Support/TokenRail`. Prompts and completions stay out of storage. File writes are serialized and atomic. A local notification refreshes the panel after a write. A model retains up to 30 active days, with older dates pruned on the next write to that model. Each non-demo source supports up to 128 models.

## Build and check

Use Rust 1.89 or later and Xcode Command Line Tools on the Mac.

```sh
cargo test --locked
./build.sh
open dist/TokenRail.app
./measure-idle.sh
```

To build for both architectures, install both targets with `rustup target add aarch64-apple-darwin x86_64-apple-darwin` and use `UNIVERSAL=1 ./build.sh`. The CLI and accounting tests can also run on Linux.

The idle check samples cumulative CPU time, CPU percentage and resident memory over one minute. Compare readings after the dot collapses, with a card pinned and after several settings edits. RSS includes shared system pages. AppKit needs memory even when idle. The application schedules a one-shot collapse after launch and pointer exit and uses system notifications for day, display, wake and usage changes. No continuous redraw loop runs.

Provider SVGs come from [Lobe Icons](https://github.com/lobehub/lobe-icons), package version 1.107.0, with white fill and fixed size. See [the MIT license](icons/LICENSE). Marks belong to their respective owners.
