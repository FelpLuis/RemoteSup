# UpDown Suporte (RemoteSup)

Suporte remoto (estilo AnyDesk/TeamViewer) com 3 partes:

| Parte | Pasta | O que faz |
|---|---|---|
| **Servidor + Painel web** | `server/` | API, painel do administrador, relay entre agentes e técnicos |
| **App do usuário** (`UpDownSuporte.exe`) | `clients/agent.py` | Instalado no PC: compartilha tela, recebe mouse/teclado, chat, abre chamados, recebe arquivos. Roda como administrador e inicia sozinho no logon |
| **App do administrador** (`UpDownSuporteAdmin.exe`) | `clients/admin.py` | Acessa a máquina, responde chamados, envia arquivos, chat |

## 1. Servidor (LXC Debian/Ubuntu no Proxmox, sem SSH)

Tudo pelo **Console** do container na interface web do Proxmox (CT → Console), como root:

```bash
apt-get update && apt-get install -y git
git clone -b claude/exciting-keller-uhkkxb https://github.com/FelpLuis/RemoteSup.git /opt/updown-suporte
# repositório privado: https://SEU_TOKEN@github.com/FelpLuis/RemoteSup.git
cd /opt/updown-suporte/server && ./install.sh
```

O `install.sh` instala o Node 22, gera `config.json` com **chave de registro e senha do admin aleatórias** (mostradas na tela; anote),
cria um certificado HTTPS para o IP `190.111.110.13` e registra o serviço systemd `updown-suporte` (reinicia sozinho, sobe no boot).
Para atualizar: `git pull && ./install.sh`. Logs: `journalctl -u updown-suporte -f`.

Alternativa sem git no container — no shell do **host** Proxmox: `pct push <CTID> updown.tar.gz /root/updown.tar.gz`.

**Redirecionamento (porta alta):** encaminhe **TCP 48080** do IP público `190.111.110.13` para o IP interno do container
(no host Proxmox ou no roteador/firewall). É a única porta: painel, API e conexões dos apps passam por ela.
Para usar outra porta, altere `port` em `server/config.json` e rode `./install.sh` de novo.

Painel: `https://190.111.110.13:48080` (o navegador avisa que o certificado é próprio — aceite uma vez).
Teste: `npm test`.

## 2. Gerar os .exe

Automático: o workflow **Build Windows apps** (GitHub Actions) gera `UpDownSuporte.exe`, `UpDownSuporteAdmin.exe` e `config.json` como artefato.

## 3. Instalar o agente no PC do usuário (serviço do Windows)

Numa pasta fixa (ex.: `C:\Program Files\UpDownSuporte`) coloque:
- `UpDownSuporte.exe`
- `config.json` — `{ "server": "https://190.111.110.13:48080", "enrollKey": "<chave do install.sh>" }`
- `server.cer` — baixe de `https://190.111.110.13:48080/server.cer` (os apps só confiam nesse certificado)

Execute `UpDownSuporte.exe` uma vez (pede UAC): ele instala o **serviço do Windows "UpDown Suporte"** (início automático,
reinicia se cair) e sai. O serviço roda como SYSTEM e mantém o agente aberto na sessão de quem estiver no computador —
inclusive na **tela de login, bloqueio e janelas do UAC**, que o técnico consegue ver e controlar. Sem ninguém logado
a máquina continua online.

- Remover: `UpDownSuporte.exe --uninstall`
- Atualizar: `--uninstall`, troque o exe, execute de novo.
- Arquivos recebidos: `C:\Users\Public\Downloads\UpDownSuporte`.

A máquina aparece no painel → **Máquinas** → escolha o **usuário vinculado**.

## 4. App do técnico

`UpDownSuporteAdmin.exe` + `server.cer` na mesma pasta. Servidor: `https://190.111.110.13:48080`.

## Manter conectado

- **Login** (painel e app do técnico): marcado = fica logado por 30 dias, mesmo se o servidor reiniciar; desmarcado = 12 h / até fechar a aba. "Sair" invalida o login no servidor.
- **Sessão remota**: com "Manter conectado" marcado no visualizador, se a máquina reiniciar ou a rede cair a janela espera e reconecta sozinha. Não reconecta se o usuário encerrou o acesso.
- **Conexões**: ping a cada 30 s mantém o redirecionamento de porta aberto e detecta quedas; agente e app reconectam a cada 3 s.

## Fluxo

- **Painel**: cria usuários e administradores, vincula usuário ↔ máquina, vê dados das máquinas (SO, CPU, RAM, disco, IP, online), atende chamados (responder, status, responsável) e **direciona** uma máquina/chamado para o app de um técnico (abre um aviso "Conectar agora?" no app dele).
- **App admin**: lista de máquinas (duplo clique conecta), controle remoto com mouse/teclado, chat, envio de arquivo (vai para `Downloads\RemoteSup` do usuário), chamados (assumir, responder, fechar, conectar à máquina).
- **App usuário**: abas Início / Chat / Chamados. Quando um técnico conecta, aparece uma faixa vermelha e o botão **Encerrar acesso remoto**. Fechar a janela só minimiza.

## Identidade visual

Paleta UpDown (`#1b0688`, `#2100cf`, `#00bff2`, `#c16ffd`, `#01017a`) no painel (`server/public/index.html`) e nos apps (`clients/common.py`, função `brand`).
Símbolo em `server/public/favicon.svg` (favicon e logo do painel); ícone dos apps em `clients/assets/icon.png` / `icon.ico`.
Para usar os arquivos oficiais da marca, substitua esses três arquivos mantendo os nomes.

## Limitações conhecidas

- Somente o monitor principal; ~8 fps em JPEG (bom em rede local, pesado em internet lenta).
- Ctrl+Alt+Del não pode ser enviado (use o menu Iniciar → Bloquear/Sair). Sessões RDP do PC não são atendidas, só a sessão do console.
- Teclas mortas de acento (teclado ABNT) podem não funcionar no controle remoto; digite pelo chat ou use a área de transferência.
- Banco em `server/data.json` (arquivo único) — suficiente para algumas centenas de máquinas.
