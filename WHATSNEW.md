## v3.13b1

- Add a playback format setting to every TTS agent, which lets Home Assistant convert the audio to MP3 for players that cannot play the provider's format, such as Assist in Safari and the iOS app
- Start new OpenAI Realtime and Groq TTS agents on MP3 playback
- Add a request timeout setting to Kokoro, Chatterbox and Custom entries, for servers that load their model on the first request after being idle
- Wait for the retry of a failed request instead of giving up while it runs
- Stop sending the same request again to a server that did not answer in time
- Keep the announcement volume set until a slow server has answered, instead of restoring it after a minute
- Stop cutting off a long streamed clip after 60 seconds
- Add an option to split replies that are already complete into sentences, so a slow server starts speaking sooner
- Add a Lokutor preset
