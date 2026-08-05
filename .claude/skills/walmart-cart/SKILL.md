---
name: walmart-cart
description: Add items to a Walmart shopping cart using browser automation via AppleScript + Chrome JS injection. Use this skill whenever the user wants to add groceries or products to their Walmart cart, do Walmart shopping, buy items on Walmart, or replenish supplies via Walmart. Trigger this skill even if the user just says something like "add these to my Walmart cart" or "do my Walmart shopping". Assumes the user is already logged in to walmart.com in their regular Google Chrome.
---

# Walmart Cart Skill

Add items to a Walmart cart using `walmart_cart.applescript`, which drives the user's real, already-running Google Chrome window via AppleScript (no separate automation browser, no CloakBrowser profile). It opens one new tab per item, reads the search results with a JS snippet injected via Chrome's `execute ... javascript` AppleScript command, and clicks "Add to cart" on the best match.

## Script Location

```
~/dev/automation/claude-chrome-walmart/walmart_cart.applescript
~/dev/automation/claude-chrome-walmart/walmart_pick_and_click.js
```

## How to Run

Pass each item as a separate CLI argument:

```bash
osascript ~/dev/automation/claude-chrome-walmart/walmart_cart.applescript "hawaiian king rolls" "2% milk"
```

The script will, per item:
1. Open a new tab in the user's existing Chrome window at the Walmart search results page (reuses whatever Walmart login session is already active in that browser)
2. Wait for the page to load
3. Run `walmart_pick_and_click.js` in the tab (via `openssl base64` + `eval(atob(...))`, to sidestep AppleScript string-escaping) to find the product with the highest "Bought X+ times" badge, falling back to the first search result in page order if no badge is found
4. Click that product's "Add to cart" button — but only if its own text (or the badge's product name) plausibly contains every significant word of the searched item. If nothing on the page clears that bar (most often: the item is out of stock and only unrelated recommended products have working "Add to cart" buttons), it clicks nothing and reports `NOMATCH` instead of guessing at a substitute.

## One-Time Setup

Required before this script works:

1. In Chrome: **View > Developer > Allow JavaScript from Apple Events** — must be checked, or `execute ... javascript` fails.
2. macOS will prompt to allow automation of Google Chrome the first time this runs (System Settings > Privacy & Security > Automation). Approve it.

## Reporting

The script prints a final report to stdout, one block per item, then a summary line:

```
[item]
  Best: [product name]
  Added: [aria-label of the clicked button]

0/1 items added to cart.
```

or when nothing on the search results page was a confident match for the item (most often out of stock — see step 4 above):

```
[item]
  NO ACTION: no matching item found in search results
```

or on a genuine failure:

```
[item]
  ERROR: [reason]
```

Report back to the user using this output, in this format:

```
Added to cart:
- [item] — [product name or label shown]

Could not add:
- [item] — [reason from script output]
```

If the script exits with an error or reports a CAPTCHA/sign-in wall, report that to the user and do not retry automatically.

## Item Preferences

Some items have preferred specific product names to search for:

- **Yoplait yogurt / Yoplait protein yogurt**: Use `"Yoplait Protein Yogurt Cultured Dairy Snack Cup, Mixed Berry Flavored, 5.6 oz"` or `"Yoplait Protein Yogurt Cultured Dairy Snack Cup, Strawberry Flavored, 5.6 oz"` as the search query instead of a generic term.

## Notes

- Do NOT use MCP browser tools (`mcp__claude-in-chrome__*`) for this task — use the AppleScript, it drives the user's actual daily-driver Chrome directly.
- Each run opens a new tab per item and leaves it open — it does not close tabs after adding to cart.
- The "Bought X+ times" badge is bucketed/capped (e.g. always "5+", not an exact count) and only appears on items tied to the user's own purchase history, not a site-wide popularity metric. When multiple candidates tie at the same bucket, the first one found in page order wins — this is a known precision limit, accepted as good enough.
- The script never clicks a product unrelated to what was searched, even as a fallback — every candidate (badge or plain search result) must contain every significant word of the search term. If the actual item is out of stock and nothing else on the page qualifies, it reports `NOMATCH` and adds nothing rather than guessing at a substitute.
- If a CAPTCHA or sign-in wall is reported in the script output, stop and notify the user.
- Legacy fallback: `walmart_cart.py` (CloakBrowser/Playwright, separate stealth browser + persistent profile at `~/.walmart-cloak-profile`) still exists in this directory but is no longer the default — only use it if the AppleScript approach is unavailable (e.g. Chrome not installed, running headless/remote).
