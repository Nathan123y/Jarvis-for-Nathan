---
name: ad-spy
description: Competitor ad spy for the POD shop and jersey line - tear down competitors' best ads and listings (Etsy, eBay, TikTok Shop, Meta/TikTok ads) into hook, offer, proof, photos, title and price, compare with ours, and say exactly what to copy (the pattern, never the art). Use when asked to spy on / break down / analyse competitors, "why do theirs sell", "what are the top sellers doing", or when screenshots of other shops' ads or listings are dropped in.
---

# Ad spy

1. **Get the competitors.** In order of preference:
   - Screenshots the user drops in (search results, listing pages, ads). Read every image.
   - Official ad libraries, which are public and made for exactly this:
     TikTok Creative Center, Top Ads and Top Products (https://ads.tiktok.com/business/creativecenter, US, last 7 or 30 days, apparel or home);
     Meta Ad Library (https://www.facebook.com/ads/library, keyword, active ads. An ad that has run for weeks is making money).
   - Links the user pastes, and eBay "Sold items" searches: open them in the user's Chrome (load the Claude in Chrome
     skill first). Open a handful of pages at a person's pace. If a captcha, "verify you're human" or a block page shows,
     stop and ask for screenshots. Never work around it.
   - Reddit is closed to automation (see the reddit-access memory).
   Aim for 5-10 competitors that clearly sell: bestseller or popular-now badge, "X sold", hundreds of reviews, or an ad running for weeks.

2. **Get ours** for the same niche:
```
python3 .claude/skills/ad-spy/ours.py christmas tee      # our matching designs: titles, prices per marketplace, sales, links, a mockup path
python3 .claude/skills/ad-spy/ours.py soccer jersey
python3 .claude/skills/ad-spy/ours.py                    # price and title summary of the whole shop
```
   Look at one or two of our mockups with the Read tool, so ours are compared picture to picture.

3. **Tear each competitor down** in one table row:
   - **Hook:** what grabs in the first second (thumbnail or first video frame, the slogan size, the colour).
   - **Offer:** price, sale %, free shipping, bundle, personalisation.
   - **Proof:** reviews, sold count, badges, how long the ad has run.
   - **Photos:** model, flat lay or lifestyle shot, how many photos, any video.
   - **Title:** the first 40 characters, and which keyword and recipient come first.
   - **Design:** the kind of joke or picture, the layout and the colours.

4. **Patterns:** what 3 or more of them share is the market's signal. One competitor alone is an anecdote.

5. **Ours vs theirs:** the gaps, then up to 5 concrete changes, most likely to lift sales first. For each, say which
   of our listings it touches, how, and what it costs (Printify, ads, time). Plain words, no jargon.

6. **Save and hand off.** Write the report to `memory/ad_spy/<date>-<niche>.md`. When the user agrees, give the crew the
   patterns (not one-off fixes) so every new design uses them:
```
python3 .claude/skills/ad-spy/ours.py --tell "Best sellers put the gift recipient first in the title: 'Nurse Christmas Shirt - ...'" --days 21
python3 .claude/skills/ad-spy/ours.py --notes            # what the Designer reads now (max 8; --drop <n> removes one)
```
   The Designer reads these notes every morning until their date, and the nightly Analyst can't erase them.

Rules:
- Copy patterns, never the work. No competitor's artwork, slogan, wording, photos, brand, characters or team marks. Copied
  designs get POD shops closed, and it's their work.
- Read-only on our shop. Changing titles, prices or photos, republishing, or buying ads needs the user's OK first, and
  every cost gets flagged.
- Don't name a competitor's shop in anything we publish.
