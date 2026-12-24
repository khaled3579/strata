# Strata-G on Windows

This is the source snapshot for the local Windows installation with two RTX 3090 cards. The app and Python server are at the repository root. The files in `layout` reproduce the two launchers and their settings on drive G. The optional Nano runtime is built separately. The web UI serves all four profiles on `http://127.0.0.1:14555/`.

## Directory layout

| Location on the target machine | What goes there |
| --- | --- |
| `G:\strata\Strata-0.2.13` | Repository root with the Python environment in `.venv` and the standard Strata engine and image reader in `engine` |
| `G:\strata02` | Contents of [layout](layout), including both launchers and the two catalogs |
| `G:\strata02\strata\Strata-data` | Local model files, packs, tokenizers and MTP data referenced by the saved profiles |
| `G:\strata02\Strata-G\Mistral5-Nano-sm86` | Nano executable and tokenizer DLL built below, alongside `run_nano.py`, the tuning presets and `hot.txt` |
| `G:\strata\Strata-data\project-tools` | Local filesystem tool and optional check tools described in [Project Web](../../docs/PROJECT_WEB.md) |

Use a separate checkout for updates. Preserve your own settings when copying the layout to an existing installation. The example uses an empty directory at `G:\strata\Strata-data\project-tools\empty` as the initial working folder for the file tool. Create that empty folder when enabling the tool and select a project in the web UI. No personal project path or saved conversation is needed.

For a fresh machine, prepare the [standard engine and Python environment](../../docs/SOURCE_INSTALL.md) first. Supply the model files separately. The paths are specific to this installation, including the catalog path in `serve/server.py` and the state directory in `serve/nano_web.py`. The launcher validates all listed profiles before starting. The standard Strata server can also run without the G-drive launcher.

| Menu | Profile | Image input in this configuration |
| --- | --- | --- |
| 1 | Qwen3.8 Flash Next IQ3_S | Yes |
| 2 | DatKurai Coder IQ1_M | Yes |
| 3 | OrcaRouter IQ3_XXS | No |
| 4 | Mistral 5 Nano 95B A7B | No |

## Build the optional Nano runtime

The [engine sources](nano/engine/src/nemochonk) are based on [alesha-pro/Strata at 5876228](https://github.com/alesha-pro/Strata/tree/5876228bdf55d9b6a699731255db049396f0d8ea/engine/src/nemochonk) under the [MIT license](nano/LICENSE). This snapshot contains the local changes in `nc_engine.cu`, `nc_engine.hpp` and `nc_main.cpp`, the headers and codec used by the standalone target, and the [Tekken bridge](nano/tekken_bridge.cpp). The parent engine build is separate, so the command sets its version explicitly.

Use an x64 Visual Studio 2022 developer command prompt with CMake, Ninja and CUDA Toolkit 12.9 on PATH. Run these commands from the repository root. The build targets Ampere SM 86.

```bat
set "NANO=%CD%\integrations\strata-g\nano"
cmake -S "%NANO%\engine\src\nemochonk" -B build-nano -G Ninja -DCMAKE_BUILD_TYPE=Release -DNEMOCHONK_VERSION=0.1.83 -DCMAKE_CUDA_ARCHITECTURES=86 -DNEMOCHONK_PTXAS_VERBOSE=ON "-DCMAKE_CXX_FLAGS=/utf-8 /EHsc /DWIN32 /D_WINDOWS" "-DCMAKE_CUDA_FLAGS=-Xcompiler=/utf-8"
cmake --build build-nano --target strata-nemochonk nc_unit_test --parallel 3
pushd build-nano
cl /nologo /LD /utf-8 /O2 /EHsc /std:c++20 /I"%NANO%\engine\src\nemochonk" "%NANO%\tekken_bridge.cpp" /Fe:tekken_bridge.dll
popd
```

Copy `strata-nemochonk.exe` and `tekken_bridge.dll` from `build-nano` to the Nano runtime directory. The [Nano launcher](layout/Strata-G/Mistral5-Nano-sm86/run_nano.py) lists the four required local weight shards and companion files. The expert placement profile `hot.txt` contains aggregate counts from a benchmark. It has no prompts or weights. The web profile uses a 262,144-token context. The independent console launcher has its own smaller default.

## Verify and start

```bat
G:\strata02\Start-Strata-G.bat --check
G:\strata02\Start-Strata-G.bat
```

The first command checks local files without starting a model. To load Nano directly through the web server, run `G:\strata02\Start-Strata-G.bat --model 4`. To use the independent console instead, use `Start-Mistral5-Nano-2x3090.bat` with enough free GPU memory.

## OpenCode

Merge the `provider.strata` entry from [provider.json](opencode/provider.json) into your own OpenCode configuration. Copy [strata-models.mjs](opencode/strata-models.mjs) to a local tools directory and append its absolute `file:///` URL to your OpenCode `plugin` list. Keep existing providers and plugins. The local provider uses a placeholder key. If the server requires authentication, keep the real credential outside this repository.

The plugin reads the local Strata catalog, watches model selection and starts the G-drive launcher when needed. It uses the same local listener as the web UI. Model weights, compiled binaries, virtual environments, runtime logs and personal OpenCode settings are excluded.

