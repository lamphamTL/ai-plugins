from pathlib import Path

NOTIFICATION_TITLE = "Codex"
USAGE_DIR = Path.home() / ".codex/token-usage"
USAGE_JSONL = USAGE_DIR / "usage.jsonl"
STATE_JSON = USAGE_DIR / "state.json"

# Credits per million tokens (Standard mode). Multiply by CREDIT_TO_USD for USD.
# Source: https://help.openai.com/en/articles/20001106-codex-rate-card
RATES = {
    "gpt-6.3-astra":     {"ri": 200,    "ro": 1000, "rc": 10},
    "gpt-6.2-astra":     {"ri": 200,    "ro": 1000, "rc": 10},
    "gpt-6.2-sol":       {"ri": 50,     "ro": 250,  "rc": 2.5},
    "gpt-6.2-cyber":     {"ri": 1000,   "ro": 5000, "rc": 50},
    "gpt-6.1-sol":       {"ri": 50,     "ro": 250,  "rc": 2.5},
    "gpt-6.1-terra":     {"ri": 25,     "ro": 125,  "rc": 1.25},
    "gpt-6-astra":       {"ri": 250,    "ro": 1250, "rc": 25},
    "gpt-6-sol":         {"ri": 50,     "ro": 250,  "rc": 5},
    "gpt-6-luna":        {"ri": 2.5,    "ro": 12.5, "rc": 0.25},
    "gpt-6-cyber":       {"ri": 500,    "ro": 2500, "rc": 50},
    "gpt-5.6-sol":       {"ri": 125,    "ro": 750,  "rc": 12.5},
    "gpt-5.6-terra":     {"ri": 50,     "ro": 300,  "rc": 5},
    "gpt-5.6-luna":      {"ri": 5,      "ro": 30,   "rc": 0.5},
    "gpt-5.6-cyber":     {"ri": 312.5,  "ro": 1875, "rc": 31.25},
    "gpt-5.5":           {"ri": 125,    "ro": 750,  "rc": 12.50},
    "gpt-5.5-cyber":     {"ri": 312.5,  "ro": 1875, "rc": 31.25},
    # GPT-5.4 / 5.4 mini are gone from Codex under ChatGPT sign-in; kept for
    # API-key sessions and older transcripts.
    "gpt-5.4":           {"ri": 62.50,  "ro": 375,  "rc": 6.25},
    "gpt-5.4-mini":      {"ri": 18.75,  "ro": 113,  "rc": 1.875},
    "gpt-5.3-codex":     {"ri": 43.75,  "ro": 350,  "rc": 4.375},
    "gpt-5.2":           {"ri": 43.75,  "ro": 350,  "rc": 4.375},
    # Code review runs on GPT-5.3-Codex per the rate card.
    "codex-auto-review": {"ri": 43.75,  "ro": 350,  "rc": 4.375},
}
DEFAULT_RATE = RATES["gpt-6.2-sol"]
# Not published by OpenAI; inferred from the GPT-6 Astra row
# (250/25/1,250 credits vs $10/$1/$50 per million tokens).
CREDIT_TO_USD = 0.04
