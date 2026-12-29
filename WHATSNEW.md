## v3.13b2

- Tell the OpenAI Realtime model more strictly to read the text as it is, without an introduction, a closing sentence or a translation
- Do not ask the OpenAI Realtime API again after a timeout, because both requests would be billed
- Leave music alone that starts right after an announcement on a Sonos or Music Assistant speaker that was idle
- Resume the music on speakers such as Chromecast with Spotify when an announcement fails before it plays
- Restore the real volume when two long announcements overlap on one speaker
- Restore the volume of a speaker that was unavailable at the end of an announcement as soon as it is back
- Report an error when a server answers without audio, instead of caching the silence
- Keep announcements working when the length of the audio cannot be measured
- Keep the Kokoro or Chatterbox preset when the address of the server changes
- Offer the Realtime models and PCM on every entry whose address starts with wss://
- Keep what was typed when a settings form reports an error
- Do not report a deleted voice when only the voice of a single call was wrong, and remove the report together with its agent
- Migrate old entries that have no API key
