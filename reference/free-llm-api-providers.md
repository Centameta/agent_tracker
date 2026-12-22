# Free LLM API providers for Hermes

Models are ranked by quality first. DeepSeek V4.1 Flash is the best free model found, and today only NVIDIA NIM is reported to serve it free without a card. Checked December 18, 2026; exact caps live in each provider's console.

## Models ranked by quality

Scores are the Artificial Analysis Intelligence Index. Versions of the index differ, so compare scores only roughly.

| Rank | Model | Index score | Where it is free | Status |
| --- | --- | --- | --- | --- |
| 1 | DeepSeek V4.1 Flash 1214 (released Dec 14, 2026) | 38 to 41, depending on setting; second among open models | NVIDIA NIM, about 40 requests per minute, no card | Free listing found on one directory site; confirm in your NVIDIA model list |
| 2 | DeepSeek V4 Flash | Not checked | NVIDIA NIM; AMD Radeon Cloud (DeepSeek-V4-Flash-0731); an OpenRouter :free variant reported at a few hundred requests per day | Reported by directories; confirm in each console |
| 3 | GLM-4.7-Flash, GLM-4.5-Flash | GLM-4.7-Flash: 15 | Z.ai, free per the official pricing page | Confirmed; rate limit shown only in the logged-in console |
| 4 | gpt-oss-120b | Mid-twenties on an older index version | Groq (1,000 requests and 200,000 tokens per day, 8,000 tokens per minute); Cloudflare free list | Confirmed on Groq's limits page |
| 5 | Gemini Flash-Lite | Not checked | Google AI Studio, roughly 500 requests per day | Sources disagree on the number |
| 6 | Llama 3.3 70B | 9 on an older index version | Cloudflare free list | Weak; skip for agents |

V4.1 Flash is also offered on OpenCode Go (paid, card required) and Vultr ($300 trial credits, card required), so neither counts as free.

## Providers and their limits

| Provider | Free limit | Card | Notes |
| --- | --- | --- | --- |
| NVIDIA build.nvidia.com | About 40 requests per minute per model | No | Prototyping only. The 40 figure is a community report; NVIDIA publishes no universal quota. Check your account page. |
| AMD Radeon Cloud (Token Factory) | Daily quota; one site reports about $10 of usage per day | No | Free per AMD's terms. China developer site only. |
| OpenRouter | 20 per minute, 50 per day on :free models; 1,000 per day after $10 of credits | No | A one-time $10 top-up raises the daily cap. |
| Z.ai | Flash models priced at $0; no published rate limit | No | Limits show in the logged-in console. |
| Groq | 30 requests per minute, 1,000 per day, 8,000 tokens per minute | No | Keep prompts lean. Check your console for your exact limits. |
| Cloudflare Workers AI | 10,000 Neurons per day, shared across models, reset 00:00 UTC | No | Small models stretch the allowance far more than large ones. |
| Gemini API | About 20 per day on Flash, about 500 per day on Flash-Lite | No | Free-tier prompts may train Google's models. Keep private data off it. |
| OpenCode Zen | Daily cap unpublished | No | Models are free for a limited time and work only inside OpenCode. Weak for agents. |

## Out

- Cerebras: now a $5 trial that expires after 30 days and needs a verified payment method. Confirmed by your own test.
- Mistral: no longer offers a free API.

## Live `fallback_providers` chain

The live chain in `/opt/data/config.yaml` (`fallback_providers`, 7 entries, in order). The primary model is `custom` / `deepseek-v4.1-flash-value` on CoralBricks; the chain below is tried in order when the primary returns an error such as HTTP 429.

| Order | Provider | Model | Base URL |
| --- | --- | --- | --- |
| 1 | `tokenlab-amd` | `DeepSeek-V4.1-Flash` | `https://api.tokenlab.amd.com/v1` |
| 2 | `opencode-zen` | `deepseek-v4.1-flash-free` | `https://opencode.ai/zen/v1` |
| 3 | `openrouter` | `nvidia/nemotron-3-ultra-550b-a55b:free` | `https://openrouter.ai/api/v1` |
| 4 | `nvidia` | `private/nvidia/nemotron-3.5-super-120b-a12b` | `https://integrate.api.nvidia.com/v1` |
| 5 | `kilocode` | `nvidia/nemotron-3.5-super-vl:free` | `https://api.kilo.ai/api/gateway` |
| 6 | `openrouter` | `z-ai/glm-5.3:free` | `https://openrouter.ai/api/v1` |
| 7 | `gemini` | `gemini-4-hydrogen` | `https://generativelanguage.googleapis.com/v1beta` |

## Suggested rotation

Route the primary request through the CoralBricks `custom` key (`deepseek-v4.1-flash-value`) first. On an HTTP 429 the built-in in-run fallback chain absorbs the throttle by trying the providers in the live order above: `tokenlab-amd` DeepSeek-V4.1-Flash, then `opencode-zen` deepseek-v4.1-flash-free, then `openrouter` nvidia/nemotron-3-ultra-550b-a55b:free, then `nvidia` private/nvidia/nemotron-3.5-super-120b-a12b, then `kilocode` nvidia/nemotron-3.5-super-vl:free, then `openrouter` z-ai/glm-5.3:free, and finally `gemini` gemini-4-hydrogen.

Because the fallback chain handles LLM 429s in-run, do not add a card-level concurrency cap or a manual retry loop; a 429 only makes the turn slower, not failed. Watch the throttle pattern with `helpers/scripts/provider_429_report.py` (per-hour, per-provider 429 counts from `errors.log`). Re-check NVIDIA's model list weekly, since V4.1 Flash may appear on AMD and others later.

## Sources

- [DeepSeek V4.1 Flash 1214 on Artificial Analysis](https://artificialanalysis.ai/models/deepseek-v4-1-flash)
- [Open model leaderboard](https://artificialanalysis.ai/models)
- [DeepSeek V4.1 Flash 1214 on OpenRouter](https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214)
- [Free DeepSeek V4.1 Flash providers](https://freeaiapi.org/models/deepseek-v4-1-flash)
- [Z.ai pricing](https://docs.z.ai/guides/overview/pricing)
- [Groq rate limits](https://console.groq.com/docs/rate-limits)
- [Cloudflare Workers AI pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/)
- [OpenRouter pricing](https://openrouter.ai/pricing)
- [Gemini API rate limits](https://ai.google.dev/gemini-api/docs/rate-limits)
- [AMD Radeon Cloud terms](https://amd-aim.github.io/radeon-cloud-docs/api/terms/)
