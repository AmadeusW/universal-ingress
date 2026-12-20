# Universal Ingress

Capture Pebble Index voice transcriptions and incoming Twilio SMS in your Obsidian daily notes. A Cloudflare Worker receives the webhooks and stores events in D1. The included `watch.py` script reads those events and writes them into your vault, catching up after your computer has been offline.

## Use case

On a walk, record say anything to the [Pebble Index ring](https://github.com/coredevices/mobileapp/blob/6361b3310bd6cf42e528cc60fac38d4cd1c21aec/experimental/src/commonMain/kotlin/coredevices/ring/external/indexwebhook/INDEX_WEBHOOK_API.md). The ring transmits audio to your phone which transcribes. The phone calls the webhook, running on CloudFlare. The webhook pushes notification to the watcher, and the transcription appears under **Received notes** in your daily note. Then, watcher invokes `hermes` (or agent of your choice) to act on your command.

## Get started

[Try it locally with curl](development.md#try-it-locally) to send a sample transcription and read it back. You only need Node.js and npm for this step.

[Deploy your own Worker](development.md#deploy) to receive real webhooks, then [connect the watcher to your vault](development.md#write-events-to-obsidian).
