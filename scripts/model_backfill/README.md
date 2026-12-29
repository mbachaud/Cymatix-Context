# Model backfill

A local model reads each piece of a store once and writes what the piece is
about, other words for it, and five questions it answers. On a big store that
takes days, so this runs as a job that can be paused, killed and carried on, with
a small window to look at it. **Experimental:** nothing in Cymatix uses the text
yet, and whether it helps search is still being measured.

| File | What |
|---|---|
| `backfill.py` | The run, and commands for it: `run`, `resume`, `pause`, `status`, `take-over`, `export` |
| `window.py` | The window behind the desktop icon |
| `prompts.py` | The prompt. Its hash is part of each fingerprint, so a change starts every job over |
| `install.ps1` | Windows: copies the program, makes the icon and the ten-minute task. Starts nothing |

It needs Python 3.11 or later with Tk, and Ollama.

## What happens when

| | |
|---|---|
| Pause | The piece in hand is finished and the model server ends, which frees the GPU |
| Pause for 3 hours | The same, and it carries on by itself |
| Restart, crash, power cut | Each piece is saved as it is written. The task starts the run again within ten minutes of the next sign-in |
| Another program fills the GPU | At the start, it waits until enough memory is free. Once it runs, it does not make room: press Pause |
| A piece fails | It is tried three times, the last time shortened, then set aside |
| The model server fails | It is started again. If that does not help, the window says so and the task tries every ten minutes |
| The model changes under the same name | The run stops, because the new text would not match the rest |
| Pieces are added to the store | They are noted at the next start. Once it has finished, press Look for new pieces |

The store is opened read-only. The text goes to `job.db` in the job's folder,
under sha256(path + text), the model's digest and the prompt's hash.

## job.json

```json
{
  "name": "My documents",
  "store": "D:/stores/genome.db",
  "path_after": "/corpus/",
  "model": "ornith-1.5:9b",
  "port": 11545,
  "gpu_free_mb": 7500,
  "server": ["C:/Users/me/AppData/Local/Programs/Ollama/ollama.exe", "serve"],
  "server_env": {"OLLAMA_MODELS": "D:/models"},
  "task": "Cymatix backfill"
}
```

`path_after`: the model sees the file path after this part, and the fingerprint
uses the same, so it does not depend on where the files lay. The run has an Ollama
server of its own on `port`, so that pausing ends that one and no other.
Optional: `seconds_each` is a first guess for the time left, until
the run has measured it, and `before_start` is the text of the question the window asks
before the first start.
