# Next Watch for Windows

Download **Next-Watch.exe** from [Releases](https://github.com/graglihas/next-watch/releases/latest) and double-click it in a folder where you can save files. The executable includes the web interface and Python runtime. It starts Next Watch at [http://127.0.0.1:8123/](http://127.0.0.1:8123/) and opens your default browser. Use **Close app** in the sidebar to stop the local server. Opening the executable again while it is running reopens the existing dashboard.

Choose **Try demo** to explore the questionnaire, recommendations and theatre views with fictional data. The demo works offline and leaves your recommendation history untouched.

For personal recommendations, open **Settings**. Enter your own Trakt client ID and AI provider settings, choose your country, add the streaming services you use, and save. Then click **Connect Trakt**. For the terminal app, copy **config.example.json** to **config.json**, fill in your own values, and run **next_watch.bat** on Windows or **python next_watch.py**. The Trakt app redirect URI is **http://localhost:8123/callback**. Trakt supports localhost callbacks for Development apps. See [Trakt’s app setup guide](https://developer.trakt.tv/docs/create-an-app). The AI endpoint can be an OpenAI-compatible Chat Completions URL or its base URL. An **AI_API_KEY** environment variable takes precedence over the saved key.

## How the terminal and web apps work

| Terminal workflow | Browser workflow |
| --- | --- |
| Trakt OAuth and cached login | Connect Trakt in Settings. Both versions reuse the token file beside the executable. |
| Watch history, watchlist, Trakt recommendations, recent releases and reviews | The web app calls the terminal app’s existing Python functions for data collection and ranking. |
| Optional AI-generated preference questions | Select multiple options, enter your own answers or skip the questions. |
| Five ranked picks, followed by accept, reject or quit | Accept a lineup, request another round with new titles or end the session. History displays saved feedback. |
| English, Hindi and Japanese theatrical releases | Open In theatres to load and filter the results. The source reflects Trakt release and box-office data. Check your cinema for local showtimes. |

Keep the executable beside **config.json**, **tokens.json** and **recommendation_history.json**. These files are created locally as needed. The download contains sample settings with placeholders for credentials. Settings, refreshed Trakt tokens and recommendation feedback are saved to that folder. The application serves the interface over loopback and sends viewing context and preferences to the configured AI provider when generating personalized picks.

Click a matched title in recommendations or theatre listings to open its Trakt entry. Hover over the title, focus it with the keyboard, or use its info button to see the Trakt poster and description when available. The local app caches preview data and artwork as you open cards. [Trakt media links](https://developer.trakt.tv/docs/website-media-links) · [Trakt images](https://developer.trakt.tv/docs/images)

## Build

From this directory, run **python -m pip install -r requirements.txt "PyInstaller>=6.11,<7"**, then **.\build_web.ps1**. The build writes **Next Watch.exe** here and bundles the local web files and Python runtime. Configuration, credentials and history stay outside the executable. For development, run **python web_app.py** or add **--no-browser** to start the server without opening a tab. [PyInstaller packaging documentation](https://pyinstaller.org/en/stable/operating-mode.html)

The hero artwork is **web/observatory.webp**, generated with the built-in image tool. Prompt used for the artwork follows.

> Landscape 3:2 background photograph for a premium dark local movie recommendation dashboard. A weathered hilltop astronomical observatory dome and tiny adjacent concrete building on the RIGHT two thirds of a rugged ridge at late dusk, mist in the valleys and ridges receding into the distance, hazy warm apricot sunset confined to the right horizon, dark saturated aubergine and lavender-blue atmospheric haze and sky, deep purple shadows, a few warm lights in the building, antique cinematic science-fiction mood, ultra-realistic still photography with restrained fine film grain. Camera pulled back so the observatory is visible along the middle heights of the right half and can be cropped panoramic. Left third is mostly dark soft haze and low-contrast mountain silhouette, suitable for overlaying white interface copy. Premium theatrical lighting, rich dark purple cinematic grade. Landscaped scene only, no people, no letters, no logos, no title or graphical overlay.
