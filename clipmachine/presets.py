"""Starter niche playbooks. The style prompt is what the clip-picker optimises for."""

PRESETS = {
    "streamers": dict(
        name="Streamers - IRL & Just Chatting",
        description="Live-stream moments from creators running paid clipping campaigns (Kick / Twitch / YouTube Live).",
        keywords="IRL stream, just chatting, live reaction",
        default_hashtags="streamer clips",
        style_prompt=(
            "PICK, in this order:\n"
            "- Outcome-first moments: the reaction, punchline or 'he actually did it' can open the clip, then show how it got there\n"
            "- Strong emotion peaks: disbelief, rage, laughing fits, shock, cringe, wholesome. Neutral moments are skipped\n"
            "- Confrontations: arguments with chat, strangers or guests, call-outs, bans, getting kicked out, security showing up\n"
            "- Chat-driven escalation: donations or TTS that trigger a reaction, dares, bets, challenges, chat votes\n"
            "- Collab firsts: first meeting, roasts, confessions, rivalries, surprise guests\n"
            "- Hot takes and rants where the opinion is clear in the first sentence\n"
            "- Wins and fails with stakes said out loud ('if I lose this I'm shaving my head')\n"
            "SHAPE:\n"
            "- Start where the tension already exists; cut the setup. 15-35s is ideal, up to 60s only if it keeps escalating\n"
            "- End right after the reaction peaks, never on reading chat or saying goodbye\n"
            "- A stranger who has never seen this streamer must get it\n"
            "HOOK TEXT (max 8 words): state the stakes or the outcome, e.g. 'He got kicked out mid-stream', "
            "'Chat paid $500 for this'. Only what actually happens in the clip\n"
            "CONTEXT NOTE: one line of real context: who they are, what is at stake, what happened right before\n"
            "SKIP: music or other people's videos/TV/sports playing (copyright), anything sexual, minors, home addresses, "
            "gambling promos, slurs; moments that only work visually with no verbal reaction; intros, outros, "
            "waiting, sponsor reads; anything that breaks the campaign rules"
        ),
    ),
    "money_podcasts": dict(
        name="Money & Business Podcasts",
        description="Finance, entrepreneurship and career podcasts: high-value audience, evergreen clips.",
        keywords="business podcast, money advice, entrepreneur interview",
        default_hashtags="money business podcast",
        style_prompt=(
            "PICK, in this order:\n"
            "- Contrarian claim + proof: a surprising opinion in the first sentence, then the reasoning or math\n"
            "- Specific numbers: revenue, salaries, prices, ages, percentages. Numbers make the best hooks\n"
            "- Step-by-step frameworks that finish inside the clip: '3 things I'd do with $10k', how to negotiate a raise\n"
            "- Personal story with a turning point and a lesson: broke to rich, getting fired, a mistake that cost $X\n"
            "- Host vs guest disagreements and heated debates\n"
            "- Predictions and warnings with a clear reason\n"
            "SHAPE:\n"
            "- 30-60s. Open on the claim or number, not on the question asked; cut 'great question' and throat-clearing\n"
            "- End on the punchline or the lesson sentence\n"
            "- Must stand alone: no 'like I said earlier', no references to slides or charts\n"
            "HOOK TEXT (max 8 words): lead with the number or the claim, e.g. 'He made $2M at 23 doing this', "
            "'Stop paying off your mortgage early'. Faithful to what is said\n"
            "CONTEXT NOTE: who is speaking and why they are credible, only if the transcript says it\n"
            "SKIP: ad and sponsor reads, intros, guest bios, tangents, inside jokes; specific stock or crypto buy calls "
            "and 'guaranteed returns' (financial-advice policies); anything that needs the visuals to make sense"
        ),
    ),
    "gaming": dict(
        name="Gaming Highlights",
        description="Clutches, rage and funny moments from gaming streams. Relies more on community clips and audio spikes.",
        keywords="gaming stream, ranked, speedrun",
        default_hashtags="gaming clips",
        style_prompt=(
            "- Clutch plays and comebacks where the streamer's commentary makes the stakes clear\n"
            "- Rage and tilt moments, funny bugs, unexpected deaths\n"
            "- Trash talk and reactions to chat\n"
            "- Ideal length 15-40s. Gameplay-only moments need clear verbal reaction to be picked."
        ),
    ),
}
