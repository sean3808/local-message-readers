# Real-world use

How this project is actually used, for judging whether a scenario can happen in practice and how bad a failure would be. Reviews and `CODING_STANDARDS.md` point here. Usage figures are rough magnitudes measured in December 2026, not limits. Statements marked *(inferred)* are conclusions drawn from the evidence, not something the owner said.

## Who uses it

- **The owner, through Local Agents.** Agents working in other projects call the installed readers; people rarely type the commands themselves.
- **Other people, now and then.** The project is public and the owner sometimes shares it. They install it on their own Windows PC from the README (ADR-0009). How many use it is unknown.

## What the output is used for

Agents consolidate conversations from several channels, and the owner acts on the result, including toward other people, without always checking the phone again. A missed or misread message therefore turns into a wrong decision, not just a wrong line on a screen.

## Typical use

- About a dozen calls on a day with any use, up to about 70. These are lower bounds: calls made inside a script are not counted.
- Teams is about half of the calls; LINE and WeChat share the rest about equally. `recent`, `messages` and `search` are the most used commands.
- Usually one agent session at a time. On about one active day in ten, two sessions used the readers within the same ten minutes.
- The Archive holds about 640,000 messages in about 500 conversations (0.5 GB), over 90% of them from Teams, reaching back to 2016.
- Most calls return in a few seconds. One that refreshes Teams can take a minute or two; the slowest took about five.

## Supported limits

No upper limit on messages, Archive size or concurrent sessions has been set. Where the code has a fixed bound, the code is the authority.

## Completeness comes first

This is the owner's absolute rule, and it settles every trade-off below.

- **Over speed.** Slowness is not accepted as normal and is worth optimizing, but a faster method that could miss messages is not used. No target time has been set.
- **Over a plausible answer.** When the reader cannot be sure, it reports an error instead of returning something that merely looks right.
- **Partial reads are shown and labelled.** When one conversation could not be updated, the result still contains what is available, and names that conversation and the time its data reaches. Hiding the conversation would read as "nothing new there".

## Which errors matter most

The owner considers all of the first group very serious and did not rank within it. The two levels were proposed by an agent and confirmed by the owner.

**Most serious: not noticeable at the time, or not recoverable**

- Messages are missing but the read is reported as complete.
- A message is attributed to the wrong person or the wrong conversation.
- Chat content leaks.
- The Archive is lost or corrupted.
- The chat application itself is affected, for example messages become marked as read or the account is restricted.

**Less serious: obvious at once, and can be retried**

- The command fails with a clear error, or a channel cannot be read for now.

## What to handle, and what to leave

- **Handle problems that have happened or been reported.** A scenario that is only imagined ("someone's PC might be set up like this") does not block a change and gets no code in advance.
- **Exception:** a problem that could leak or damage data is handled even if it has never happened.

## Not supported

- Moving to a new computer automatically. It is done by hand when it happens.
- Fetching messages the desktop app never synced. The reader does not fill the gap; instead the agent reminds the user to open the desktop app, and once it has synced, reads again from the same start time (`skills/message-reader/SKILL.md` > "Is the channel behind?").
- Fetching LINE content from LINE's servers. `line-reader download` uses only what is on this computer: files the user saved or sent from it, images the user saved, and, through a decoder the user provides, a part of the cached images and video thumbnails. It does not copy files never downloaded here (the user can save the file in LINE Desktop and try again), video bodies, audio messages, anything on network or mapped drives or behind links, or a saved copy that cannot be shown to be the original's size.
- Anything other than Windows, Teams work accounts, and sending messages (see the README's Limits section).

**Needs a decoder the user provides:** encrypted WeChat images, and the images and video thumbnails LINE Desktop only cached (of which only a part can be decoded). `wechat-reader download` and `line-reader download` export them only through the configured command (`docs/wechat-image-decoder.md`, `docs/line-image-decoder.md`); none ships with this project.

**Not available yet, but wanted:** the videos LINE Desktop caches, and the cached images no decoder handles (#79). Do not treat these as permanently out of scope.

**Not ruled out**, so still supported *(inferred)*: several agents querying at the same time, and reading again soon after a chat application upgrade (for WeChat see ADR-0004).

## Sources

- Owner's answers: #58, December 2026.
- Usage: counts of reader calls in local agent transcripts over about eight weeks, and read-only row counts of the owner's Archive. No message content was read.
