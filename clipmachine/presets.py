"""Starter niche playbooks. The style prompt is what the clip-picker optimises for."""

PRESETS = {
    "streamers": dict(
        name="Streamers - IRL & Just Chatting",
        description="Live-stream moments from creators running paid clipping campaigns (Kick / Twitch / YouTube Live).",
        keywords="IRL stream, just chatting, live reaction",
        default_hashtags="streamer clips",
        style_prompt=(
            "- Reactions with a clear trigger in the transcript: shock, rage, laughing fits, disbelief\n"
            "- Chat or donation interactions that escalate; arguments and call-outs; hot takes\n"
            "- IRL chaos: confrontations, strangers, things going wrong in public\n"
            "- Collabs and guests: the first exchange, roasts, unexpected confessions\n"
            "- Ideal length 20-45s. The first line must already be mid-action.\n"
            "- Skip stretches where music is playing (copyright claims) and anything sexual or about minors."
        ),
    ),
    "money_podcasts": dict(
        name="Money & Business Podcasts",
        description="Finance, entrepreneurship and career podcasts: high-value audience, evergreen clips.",
        keywords="business podcast, money advice, entrepreneur interview",
        default_hashtags="money business podcast",
        style_prompt=(
            "- Contrarian or surprising claims backed by a concrete number or story\n"
            "- 'Here is exactly what I would do' advice that is actionable in under a minute\n"
            "- Failure / comeback stories with a specific turning point\n"
            "- Heated disagreements between host and guest\n"
            "- Ideal length 30-60s. Open on the claim, not the setup. End on the punchline or lesson."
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
