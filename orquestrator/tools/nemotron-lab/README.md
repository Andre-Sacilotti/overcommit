# nemotron-lab — VoiceChat 11B (EN) atrás de HTTP

Backend de voz separado do scheduler. Roda o fork
`sansamour/llama-voicechat.cpp` (`llama-voicechat --serve`) e mantém **uma
timeline por processo**. Documentação completa, licença e medições:
`docs/voice-models-nemotron.md`.

## Comandos

```bash
tools/nemotron-lab/nemotron-run.sh start --scheduler
tools/nemotron-lab/nemotron-run.sh status
tools/nemotron-lab/nemotron-run.sh logs 20
tools/nemotron-lab/nemotron-run.sh stop
```

Porta padrão **8997**; PID em `~/.local/state/orquestrator/nemotron.pid`;
logs em `~/.local/state/orquestrator/logs/nemotron-*.log`. `--scheduler` e
`--no-llm` não tocam no LLM do scheduler (nem em PersonaPlex/Voxtral/Kokoro).

## API

```bash
curl -s http://127.0.0.1:8997/health

curl -s -X POST http://127.0.0.1:8997/v1/voice/turn \
  -F audio=@pergunta.wav \
  -F 'system=You are a helpful voice assistant. Answer in English, briefly.'

# se vier pending=true com tool_calls:
curl -s -X POST http://127.0.0.1:8997/v1/voice/continue \
  -H 'content-type: application/json' \
  -d '{"tool_response":"<TOOL_RESPONSE>[{\"ok\":true}]</TOOL_RESPONSE>"}'

curl -s -X POST http://127.0.0.1:8997/v1/voice/reset
```

Retorno do turno: `transcript` (espelho do texto gerado; **não** é ASR do
usuário), `text`, `tool_calls`, `tool_calls_raw`, `pending`, `audio_b64`
(WAV 22.050 Hz mono), `audio_seconds`, `ms`, `rtf`.

## Avisos

- Modelo **English-only**; não usar para pt-BR.
- System prompt custa 80 ms/token de timeline (15 tokens ≈ 0,8 s de parede;
  123 tokens ≈ 6,4 s).
- O wrapper é push-to-talk (WAV fechado), não streaming; `VC_NO_BARGE=1` e
  `VC_FORCE_BOS=1` são exportados por default.
- Tool call pode vir com JSON levemente malformado; use `tool_calls[].arguments`
  (o wrapper faz o parse tolerante) e mantenha `tool_calls_raw` para debug.
- Não promover para 8998: o switch é do scheduler.
