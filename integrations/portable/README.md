# Strata Portable

**[تحميل النسخة الجاهزة · Download Strata-Portable.zip](https://github.com/khaled3579/strata/releases/latest/download/Strata-Portable.zip)** · [Release notes](https://github.com/khaled3579/strata/releases/latest)

## التشغيل على ويندوز

1. فكّ الضغط في مجلد جديد قابل للكتابة. لا تستبدل مجلد تثبيت آخر. يمكنك استخدام أسماء عربية ومسافات.
2. شغّل `Start-Strata.bat`. اختر المجلد الذي يحتوي على النماذج أو مجلد `Strata-data` الذي يضم `models`. يمكنك أيضًا وضع مجلد `models` بجانب المشغّل. أوزان النماذج غير مرفقة.
3. تفتح الواجهة على منفذ محلي مستقل. في قائمة النماذج اختر نموذجًا وافتح إعداداته قبل التحميل. من قسم Project اختر مجلد المشروع الذي تريد إتاحته للأدوات.
4. لنقل النسخة، انتظر اكتمال الطلب الحالي ثم نفّذ `Start-Strata.bat --stop`. انقل المجلد كاملًا بما فيه `.portable`. إذا تغير موقع مجلد النماذج الخارجي، نفّذ `Start-Strata.bat --choose`.

تحتاج إلى Windows x64 وتعريف NVIDIA متوافق. تحتوي حزمة `Strata-Portable.zip` على بيئة التشغيل والمحركات. إذا نزّلت الكود المصدري من GitHub فستحتاج إلى الإنترنت عند الإعداد الأول، وإلى CUDA Toolkit وVisual Studio C++ Build Tools مع Windows SDK لبناء محرك Mistral.

## Quick start

Download the ready-to-run ZIP above. GitHub’s automatic source archives require an online setup and build tools for Nano. Extract the whole ZIP into a fresh folder, double-click `Start-Strata.bat` and select your existing model folder. To update, stop the old copy, extract the new version separately and select the same model folder.

Run the following commands from the extracted directory in Command Prompt. In PowerShell, prefix the launcher with `.\`. Each command below is an alternative action.

| Command | Action |
| --- | --- |
| `Start-Strata.bat` | Start or reuse this copy and open the browser |
| `Start-Strata.bat --models "D:\My models"` | Save the selected folder and start the UI |
| `Start-Strata.bat --choose` | Choose a different folder after stopping the portable server |
| `Start-Strata.bat --check` | Validate the discovered profiles and tooling without loading weights. Missing GGUF packs require a normal launch first |
| `Start-Strata.bat --offline` | Start with local components and skip downloads |
| `Start-Strata.bat --gpus 0,1` | Select two GPUs by nvidia-smi index. Use `--gpus 0` for one or `--gpus auto` to reset |
| `Start-Strata.bat --no-browser` | Print the local server URL |
| `Start-Strata.bat --model 1` | Load the first listed model. A full model ID also works |
| `Start-Strata.bat --opencode` | Start the installed OpenCode CLI with this copy's provider and plugin |
| `Start-Strata.bat --stop` | Stop this copy when idle |
| `Start-Strata.bat --benchmark` | Run the Nano engine benchmark with the saved web context and tuning after checking free memory |
| `Start-Strata.bat --nano-console` | Start the independent Nano console with its own 8,704-token context |
| `Start-Strata.bat --rebuild-nano` | Recompile Nano and start the UI |

Stop the portable server before changing hardware, validating files or running the standalone benchmark. The default listener is loopback on port 14565. If occupied, the launcher tries another port. Use `--port 15500` to request a specific free port. Each copy has its own identity. A busy server refuses a stop request.

## Optional web reader

Smart web mode may contact search providers and public websites. Use **الويب متوقف** to turn off automatic requests. Explicit search and read commands still work. The portable release includes the PDF parser and the Windows reader helper. Dynamic pages also need the Microsoft Edge WebView2 Runtime. See [web controls](../../docs/PROJECT_WEB.md#web-search-and-reading).

For a source build, extract the Microsoft.Web.WebView2 SDK package into a local directory. After setting up the portable environment, run the following command in PowerShell from the repository root. Replace the example directory with your SDK directory.

```powershell
.\tools\build_isolated_reader.ps1 -SdkDir "D:\SDK\Microsoft.Web.WebView2" -Portable
```

The script checks both Microsoft signatures and builds `.portable\py\Scripts\strata-webview\IsolatedReader.exe`. Omit `-Portable` when using the original `.venv` layout.

## Model files and hardware

| Profile | Required files | Picture input |
| --- | --- | --- |
| Qwen 3.8 Flash Next IQ3_S | Both [IQ3_S](profiles/strata-iq3_s.json) GGUF parts | With projector |
| DatKurai Coder Uncen IQ1_M | Both [IQ1_M](profiles/strata-datkurai-coder-uncen-iq1_m.json) GGUF parts | With projector |
| OrcaRouter IQ3_XXS | Both [IQ3_XXS](profiles/strata-orca-iq3_xxs.json) GGUF parts | Text only |
| Mistral 5 Nano 95B A7B | [Four safetensors shards and companion files](nano/run_nano.py) | Text only |

Keep complete GGUF sets in the selected folder or one subdirectory down. Use the file names in the profile templates. The two vision profiles also need `mmproj-Qwen3.8-Flash-Next-BF16.gguf` and the Strata image reader. Existing compatible packs and MTP data can live in `Strata-data/packs` and `Strata-data/mtp/rt` alongside `Strata-data/models`. Missing packs are built inside `.portable/packs` and may require tens of gigabytes of free disk space. Drafting is disabled for a GGUF profile without its MTP files. The model settings panel can discover additional compatible GGUF files using an installed profile as a template.

For [Mistral 5 Nano](https://huggingface.co/alesha-pro/Mistral-5-Nano-95B-A7B-Uncensored-Strata), keep the four shards, `params.json`, `tekken.json`, `consolidated.safetensors.index.json` and `mistral5-nano-cvec-uncensored.ncb` together. The Nano source and tokenizer bridge are in [nano](nano) under the included [license](nano/LICENSE). The expert placement counts in `hot.txt` contain no model weights.

The two-card RTX 3090 preset uses a 262,144-token web context, four CPU workers, MTP depth 3, segmented splitting and 512 draft slots. Nano checks for at least 22 GiB total and 20 GiB free per selected card and 48 GiB of available system memory and commit headroom. Plan for additional memory for long conversations and other applications. The one-card profile starts with a smaller context. Throughput varies with hardware, prompt, sampling and the cache. Check actual token rates on the destination PC.

## First run and relocation

- The launcher supports Windows x64 with compatible NVIDIA GPUs. It detects 64-bit Python 3.10–3.14 or provisions private Python 3.13. It installs packages locally, resolves Node.js for folder tools and verifies the signed Strata CUDA engine for the GGUF profiles. A compatible preinstalled engine can be placed under `.portable/engine`.
- Nano builds for the selected compute capability when a matching build is absent. Use a CUDA Toolkit that supports your GPU, C++ Build Tools and Windows SDK. The tested compiler combination for RTX 3090 includes CUDA 12.9. A different architecture can require a rebuild. Check `.portable/nano/compile.log` if compilation fails.
- Internal model paths are relative. The launcher regenerates active configurations and the OpenCode file under `.portable` when it moves. External model paths must still exist or be reselected. A missing host Python can require reprovisioning for source installations. Project access starts with an empty directory. Browser chat history belongs to the browser profile and local origin, so it does not travel with the folder.
- Choose **Strata Portable** in OpenCode. The provider ID is `strata-portable`. The plugin watches selection, checks the listener identity and loads the selected model once memory is available. The launcher passes a process-local `OPENCODE_CONFIG`. It leaves existing providers and global configuration in place. OpenCode itself must be installed.
- See [Project Web](../../docs/PROJECT_WEB.md) for project isolation, tool guidance, screenshots and build checks. Project-specific build tools and browsers may need installation on the destination PC. Diagnostics stay in `.portable/state/server.log` and `.portable/state/opencode.log`. Keep this private directory out of Git.
