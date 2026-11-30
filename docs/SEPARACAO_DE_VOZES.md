# Separação de vozes — 1ª voz, 2ª voz e coro

**Data:** 30/11/2026
**Base:** `ebb729c` (master)
**Escopo:** entender o que o Vilm já separa, o que os projetos pesquisados
entregam e por que “1ª voz + 2ª voz + coro” ainda não é automático.

---

## 1. Resposta curta

- **Extrair instrumental** usa Demucs (`htdemucs`) em 2 stems: separa
  `vocals` × `no_vocals` e **descarta o `vocals`**. Ele remove 1ª voz,
  2ª voz e coro de uma vez; sobra só a música.
- **Separar vozes (IA)** usa o UVR Karaoke 2 em duas passadas e entrega
  três arquivos:
  - `voz-principal.wav` — 1ª voz;
  - `backing-vocals.wav` — **2ª voz + coro + harmonias juntos**;
  - `instrumental.wav` — música.
- Portanto o Vilm chega a **“1ª voz × backing”**, mas **não** chega a
  **“1ª voz × 2ª voz × coro”**.

## 2. O que cada botão faz hoje

| Botão | Modelo | Passadas | Saída | Vozes |
|---|---|---|---|---|
| Extrair instrumental | Demucs htdemucs | 1 | instrumental | todas descartadas |
| Separar vozes (IA) | UVR Karaoke 2 | 2 | 1ª voz + backing + instrumental | backing = 2ª voz + coro |

O rótulo do papel no mixer passou de **“Coro”** para **“2ª voz + coro”**
para deixar claro que o stem de backing não é só coro.

## 3. Projetos pesquisados

| Projeto / modelo | O que separa | Qualidade | Licença | Onde roda | Para o Vilm |
|---|---|---|---|---|---|
| **Demucs htdemucs** (atual) | voz × instrumental | instrumental bom; vozes descartadas | MIT | local, CPU/GPU | já usado |
| **UVR Karaoke 2** (atual) | 1ª × backing, 2 passadas | 1ª voz boa; backing fraco | MIT | local, CPU | já usado; melhor opção local |
| **Musetric KARA2 student** | instrumental + 1ª + backing em 1 passada | 1ª 6,2 dB; backing 1,9 dB | Apache-2.0 | PyTorch/ONNX, GPU | não compensa: mesmo limite e mais peso |
| **MVSEP Karaoke** (BS Roformer 124 bands, SCNet XL) | 1ª × backing | SDR ~10–11 dB nos modelos top | comercial | nuvem, pago | qualidade maior, mas backing ainda é 2ª+coro |
| **MedleyVox** (Cyru5) | 2+ cantores (dueto/uníssono/main vs rest) | experimental | pesos CC-BY-4.0; código sem licença | GPU, asteroid, ~7,2 GB | só dueto; não separa 2ª de coro |
| **Singer-informed** (arXiv 2608.14516) | cantor-alvo via embedding | pesquisa | sem licença | Open-Unmix, checkpoints no Drive | não pronto para produção |
| **pyannote.audio 4** | diarização (quem canta quando) | boa para turnos | código MIT; pesos CC-BY-4.0 | local, token HF | não separa vozes sobrepostas |
| **AudioShake** | backing (harmonias/coro) ou falantes | alta | comercial | API, pago | melhor qualidade; não entrega 2ª e coro separados |
| **LALAL.AI / Moises** | 1ª × backing | boa | comercial | nuvem, pago | mesmo limite: backing = 2ª+coro |

Os números 6,2/1,9 dB são do modelo *student* do KARA 2 (mediana em mixes
reais), não do KARA 2 original; servem para mostrar que o **backing é o
ponto fraco**. A comparação de qualidade vem dos benchmarks públicos, sem
teste de escuta nesta análise.

## 4. Leitura da pesquisa

Existem três famílias de solução, e nenhuma entrega os três papéis:

1. **Lead × backing** — Karaoke 2, MVSEP, LALAL.AI, Moises, AudioShake
   backing. O backing junta 2ª voz, coro e harmonias.
2. **Multi-singer** — MedleyVox e singer-informed. Separam por **cantor**,
   não por papel; funcionam melhor em dueto/uníssono e são experimentais.
   O MedleyVox oficial não publicou pesos; os pesos do Cyru5 são CC-BY-4.0,
   o código não tem licença e o pacote tem ~7,2 GB.
3. **Diarização** — pyannote. Diz **quem canta quando**, mas não separa
   vozes sobrepostas.

**Coro é um conjunto de vozes, não um “cantor” único.** Separar 2ª voz de
coro dentro do backing é um problema ainda mais difícil; nenhum modelo
aberto faz isso com qualidade confiável. Nos cinco projetos atuais só
existem `CANTADO` e `PLAYBACK` mixados; não há arquivos separados de 1ª
voz, 2ª voz ou coro.

## 5. Recomendação

1. **Manter o Karaoke 2 como padrão** para separação automática local.
2. **Deixar explícito** que o backing é “2ª voz + coro” (feito no rótulo,
   no aviso e na mensagem de conclusão).
3. **MedleyVox** só como modo experimental opcional: instalação pesada,
   GPU, ~7 GB de pesos, para duetos/uníssono; não separa 2ª de coro.
4. **API comercial** (AudioShake/MVSEP/LALAL.AI) se a qualidade do backing
   for prioridade: áudio sai da máquina e há custo por minuto. A AudioShake
   tem separador específico de backing vocals (harmonias, runs, coro), mas
   ainda entrega **um** stem de backing.
5. **Alternativa 100% confiável:** quando houver arquivos separados de
   1ª voz, 2ª voz e coro, adicionar cada um no mixer e marcar o papel.
   O mixer já suporta `voz1`, `voz2`, `coro`, `instrumental` e `outro`.

## 6. Fontes

- UVR Karaoke 2 / audio-separator:
  <https://github.com/nomadkaraoke/python-audio-separator>
- Musetric KARA2 student (Apache-2.0):
  <https://huggingface.co/musetric/mel-band-roformer-duality-kara2-student>
- MVSEP Karaoke:
  <https://mvsep.com/algorithms>
- MedleyVox (paper e código):
  <https://github.com/jeonchangbin49/MedleyVox>
- Pesos MedleyVox (Cyru5, CC-BY-4.0):
  <https://huggingface.co/Cyru5/MedleyVox>
- Singer-informed (arXiv 2608.14516):
  <https://github.com/jocelynxu01/singer-separation-paper>
- pyannote.audio / Community-1:
  <https://huggingface.co/pyannote/speaker-diarization-community-1>
- AudioShake backing vocals:
  <https://audioshake.ai/audioshake-models/backing-vocals-separation>
- LALAL.AI lead/back:
  <https://www.lalal.ai/lead-back-vocals-remover/>

## 7. Decisão registrada

Em 30/11/2026 foi escolhido **ajustar o rótulo + documentar**, sem nova
dependência. O Karaoke 2 continua sendo o separador padrão; a separação
real de 1ª voz, 2ª voz e coro fica condicionada a arquivos separados ou a
uma integração experimental/comercial futura.
