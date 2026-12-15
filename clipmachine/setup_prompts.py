"""Claude in Chrome prompts that walk you through creating your own pages, one per platform.

You stay in control: the browser assistant fills in forms; you do logins, codes, phone checks and CAPTCHAs.
Placeholders {brand} {handle} {bio} {link} {niche} are filled in on the Account setup page.
"""

RULES = (
    "Rules: I'm signed in to my own accounts in this browser. Do the navigation, clicking and typing for me. "
    "STOP and hand over to me for any password, verification code, CAPTCHA, phone number, ID check, payment or terms checkbox. "
    "Create only this one account/page. Use exactly the details below and never invent information about me. "
    "If the handle is taken, try these in order: {handle}clips, {handle}.daily, the{handle}, then ask me."
)

DETAILS = "Details: name \"{brand}\"; handle \"{handle}\"; bio \"{bio}\"; link \"{link}\"; topic: {niche}."

PROMPTS = [
    {
        "key": "youtube",
        "title": "YouTube channel",
        "why": "For Shorts. A second channel under your Google account needs no new email.",
        "after": "In Clip Machine: niche → Our accounts → + Add account: platform youtube, publisher 'YouTube Data API' → Connect YouTube.",
        "prompt": (
            "Help me create a new YouTube channel for my clip page. " + RULES + " " + DETAILS + "\n\n"
            "1. Open https://www.youtube.com/account and choose 'Create a new channel' (or Settings > 'Add or manage your channel(s)' > 'Create a channel').\n"
            "2. Channel name: {brand}. Handle: @{handle}.\n"
            "3. Open YouTube Studio > Customization > Basic info: description = the bio above, add the link. Leave everything else default. Don't upload anything.\n"
            "4. Stop on the profile-picture and banner step and let me upload my own images.\n"
            "5. Finally tell me the channel URL and the channel ID (it starts with UC; Studio > Settings > Channel > Advanced settings shows it)."
        ),
    },
    {
        "key": "facebook",
        "title": "Facebook Page",
        "why": "For Facebook Reels, and Instagram's posting API needs a Page linked to your Instagram.",
        "after": "Add it under Our accounts as platform 'facebook' once one-click Facebook posting ships; until then post the export package.",
        "prompt": (
            "Help me create a Facebook Page for my clip page. " + RULES + " " + DETAILS + "\n\n"
            "1. Open https://www.facebook.com/pages/create\n"
            "2. Page name: {brand}. Category: 'Digital creator' (or 'Entertainment website' if that isn't offered). Bio: the bio above.\n"
            "3. Skip inviting friends and skip connecting WhatsApp. Add the link as the Page website if asked.\n"
            "4. Stop at profile picture / cover photo and let me upload them.\n"
            "5. When done, tell me the Page URL and confirm I'm listed with full control (Page settings > Page access)."
        ),
    },
    {
        "key": "instagram",
        "title": "Instagram professional account",
        "why": "For Reels and carousels. Creating it from your existing Instagram (Accounts Center) avoids a new email.",
        "after": "In Clip Machine: + Add account: platform instagram, publisher 'Export package'. It's also the handle on your carousel slides.",
        "prompt": (
            "Help me create a new Instagram account for my clip page and make it a professional (Creator) account linked to my Facebook Page. "
            + RULES + " " + DETAILS + "\n\n"
            "1. Open https://www.instagram.com/ and go to my profile > switch account > 'Add Instagram account' > 'Create new account' "
            "(this adds it to my Accounts Center so no new email is needed). If the website doesn't offer it, tell me to do this one step "
            "in the Instagram phone app instead, then continue with step 3.\n"
            "2. Username: {handle}. Name: {brand}.\n"
            "3. Edit profile: bio = the bio above, add the link.\n"
            "4. Settings > 'Account type and tools' > 'Switch to professional account' > Creator > category 'Digital creator'.\n"
            "5. Accounts Center: connect this Instagram account to my Facebook Page \"{brand}\" if it exists.\n"
            "6. Stop for the profile picture. At the end tell me the profile URL."
        ),
    },
    {
        "key": "tiktok",
        "title": "TikTok account",
        "why": "For TikTok. Keep it a personal/creator account: business accounts lose most trending music.",
        "after": "In Clip Machine: + Add account: platform tiktok, publisher 'Export package'.",
        "prompt": (
            "Help me create a TikTok account for my clip page. " + RULES + " " + DETAILS + "\n\n"
            "1. Open https://www.tiktok.com/signup and choose 'Use phone or email' > email. I'll type my email, birthday and the code.\n"
            "2. Username: {handle}. Then Edit profile: name {brand}, bio = the bio above (TikTok bios are short: shorten it to 80 characters if needed).\n"
            "3. Keep it a personal account (do NOT switch to a Business account: business accounts lose access to most trending music).\n"
            "4. Stop for the profile photo. At the end tell me the profile URL."
        ),
    },
]
