# UpDown Suporte (RemoteSup)

Suporte remoto (estilo AnyDesk/TeamViewer) com 3 partes:

| Parte | Pasta | O que faz |
|---|---|---|
| **Servidor + Painel web** | `server/` | API, painel do administrador, relay entre agentes e técnicos |
| **App do usuário** (`UpDownSuporte.exe`) | `clients/agent.py` | Instalado no PC: compartilha tela, recebe mouse/teclado, chat, abre chamados, recebe arquivos. Roda como administrador e inicia sozinho no logon |
| **App do administrador** (`UpDownSuporteAdmin.exe`) | `clients/admin.py` | Acessa a máquina, responde chamados, envia arquivos, chat |

## 1. Servidor (LXC Debian/Ubuntu no Proxmox, sem SSH)

Tudo pelo **Shell do host** na interface web do Proxmox (Datacenter → seu nó → **Shell**), como root.
Troque `105` pelo ID do container:

```bash
apt-get install -y git
git clone -b claude/exciting-keller-uhkkxb https://github.com/FelpLuis/RemoteSup.git /root/updown-suporte
# repositório privado: https://SEU_TOKEN@github.com/FelpLuis/RemoteSup.git
/root/updown-suporte/server/install.sh 105
```

Rodado no host com o ID do CT, o `install.sh` faz tudo:
1. copia a pasta `server/` para `/opt/updown-suporte` dentro do CT (liga o CT se estiver parado);
2. dentro do CT: instala o Node 22, gera `config.json` com **chave de registro e senha do admin aleatórias** (mostradas na tela; anote),
   cria o certificado HTTPS para `190.111.110.13` e registra o serviço systemd `updown-suporte` (reinicia sozinho, sobe no boot);
3. no host: **redireciona a porta TCP 48080** que chega na interface de internet para o IP do CT (iptables DNAT),
   gravado no serviço `updown-forward` para voltar após reiniciar o host. Se o CT já tiver o IP público, pula esta parte.

É a única porta: painel, API e conexões dos apps passam por ela. Para atualizar: `cd /root/updown-suporte && git pull && server/install.sh 105`
(config, certificado e dados do CT são preservados). Logs: `pct exec 105 -- journalctl -u updown-suporte -f`.

- Outra porta: altere `port` em `/opt/updown-suporte/config.json` no CT e rode o `install.sh 105` de novo.
- O IP do CT fica gravado no redirecionamento: dê um IP fixo ao CT ou rode o `install.sh` de novo se ele mudar.
- Sem acesso ao host (só ao console do CT): rode `./install.sh` dentro do CT; aí o redirecionamento da porta 48080 tem que ser feito por quem administra o host/roteador.

Painel: `https://190.111.110.13:48080`. Teste: `npm test`.

**Usar um domínio** (ex.: `suporteinterno.updown.com.br`): crie o registro DNS A apontando para `190.111.110.13`, troque
`publicHost` em `/opt/updown-suporte/config.json` pelo domínio e rode o `install.sh 105` de novo. O certificado do servidor
é reemitido cobrindo o domínio **e** o IP antigo, assinado pela mesma raiz que os apps já confiam: os PCs já instalados
continuam funcionando sem trocar nada. Para os novos, baixe o `config.json` de novo no painel (já vem com o domínio).
Painel: `https://suporteinterno.updown.com.br:48080`.

## 2. Gerar os .exe

Automático: o workflow **Build Windows apps** (GitHub Actions) gera `UpDownSuporte.exe`, `UpDownSuporteAdmin.exe` e `config.json` como artefato.

## 3. Instalar o agente no PC do usuário (serviço do Windows)

No painel → **Máquinas** → **Baixar config.json dos apps**. Esse arquivo já leva o endereço do servidor, a chave de registro
e o **certificado** (os apps só confiam nele) — não há mais nada para copiar.

Numa pasta fixa (ex.: `C:\Program Files\UpDownSuporte`) coloque `UpDownSuporte.exe` + esse `config.json`.

Execute `UpDownSuporte.exe` uma vez (pede UAC): ele instala o **serviço do Windows "UpDown Suporte"** (início automático,
reinicia se cair) e sai. O serviço roda como SYSTEM e mantém o agente aberto na sessão de quem estiver no computador —
inclusive na **tela de login, bloqueio e janelas do UAC**, que o técnico consegue ver e controlar. Sem ninguém logado
a máquina continua online.

- Remover: `UpDownSuporte.exe --uninstall`
- Atualizar: `--uninstall`, troque o exe, execute de novo.
- Arquivos recebidos: `C:\Users\Public\Downloads\UpDownSuporte`.

A máquina aparece no painel → **Máquinas** → escolha o **usuário vinculado**.

## 4. App do técnico

`UpDownSuporteAdmin.exe` + o mesmo `config.json` na mesma pasta. No primeiro login ele instala o certificado do servidor
nos certificados confiáveis do usuário do Windows (o Windows pede confirmação uma vez), e o painel passa a abrir no Edge/Chrome sem aviso.

## Atualização automática dos apps

Painel → **Máquinas** → **Publicar nova versão (.exe)** → escolha o `UpDownSuporte.exe` ou o `UpDownSuporteAdmin.exe` novo
(o painel reconhece qual é pelo nome: com "Admin" = app do técnico). Na hora:

- **Máquinas**: cada agente conectado baixa, confere e troca o próprio exe e reinicia o serviço. Se houver um acesso remoto
  em andamento, espera ele terminar. Máquinas desligadas se atualizam ao voltar.
- **App do técnico**: baixa e troca o exe e pergunta "Reiniciar agora?". Se a pasta do app não permitir gravação
  (ex.: `Program Files` sem ser administrador), aparece o aviso na barra de status — deixe-o numa pasta do usuário.

Segurança: o download só é instalado se o hash bater com o publicado **e** o exe novo responder que é o app certo
(publicar o exe errado não quebra as máquinas — ele é recusado). Só administradores logados podem publicar.
A primeira versão com atualização automática precisa ser instalada à mão; daí em diante, só pelo painel.

## Manter conectado

- **Login** (painel e app do técnico): marcado = fica logado por 30 dias, mesmo se o servidor reiniciar; desmarcado = 12 h / até fechar a aba. "Sair" invalida o login no servidor.
- **Sessão remota**: com "Manter conectado" marcado no visualizador, se a máquina reiniciar ou a rede cair a janela espera e reconecta sozinha. Não reconecta se o usuário encerrou o acesso.
- **Conexões**: ping a cada 30 s mantém o redirecionamento de porta aberto e detecta quedas; agente e app reconectam a cada 3 s.

## Fluxo

- **Painel**: cria usuários e administradores, vincula usuário ↔ máquina, vê dados das máquinas (SO, CPU, RAM, disco, IP, online), atende chamados (responder, status, responsável) e **direciona** uma máquina/chamado para o app de um técnico (abre um aviso "Conectar agora?" no app dele).
- **App admin**: lista de máquinas (duplo clique conecta), controle remoto com mouse/teclado, chat, envio de arquivo (vai para `Downloads\RemoteSup` do usuário), chamados (assumir, responder, fechar, conectar à máquina).
- **App usuário**: Início / Chat / Chamados. Quando um técnico conecta, aparece uma faixa vermelha com o botão **Encerrar acesso**. Inicia com o Windows direto no ícone da bandeja (ao lado do relógio); fechar a janela só a esconde lá. Não há opção de sair: o app roda como SYSTEM (usuário comum não consegue finalizar) e o serviço o reabre em segundos se ele cair.

## Identidade visual

Paleta UpDown (`#1b0688`, `#2100cf`, `#00bff2`, `#c16ffd`, `#01017a`) no painel (`server/public/index.html`) e nos apps (`clients/common.py`, função `brand`).
Logo oficial UpDown Internet (versão para fundo escuro) em `server/public/logo.png` (painel) e `clients/assets/logo.png` (cabeçalho dos apps, 38 px de altura);
símbolo em `server/public/favicon.svg`; ícone dos apps em `clients/assets/icon.png` / `icon.ico`.
Para usar os arquivos oficiais da marca, substitua esses arquivos mantendo os nomes (os .png/.ico entram no .exe no próximo build).

## Chamados e relatórios

Os chamados ficam num banco SQLite (`chamados.db`, ao lado do `data.json`; Node 22.13+). Na primeira execução os chamados antigos do `data.json` são migrados.
O painel tem a página **Relatórios**: período, total/resolvidos, tempo médio de 1ª resposta e de solução, gráfico por dia, por técnico, status, usuário e máquina, e **Exportar CSV** (abre no Excel).
Backup: copie `/opt/updown-suporte/chamados.db` (com o serviço parado, ou use `sqlite3 chamados.db ".backup copia.db"`).

## Diretório (estilo AD)

Aba **Diretório** do painel web: organize os computadores em unidades (setores) e gerencie as **contas locais do Windows** de cada um — criar, redefinir senha (com troca no próximo logon), ativar/desativar, desbloquear, dar/tirar administrador e excluir. "Aplicar na unidade" faz a mesma ação em todos os computadores online do setor. Toda alteração fica no histórico (quem, onde, quando; a senha nunca é gravada). O computador precisa estar online; a última conta administradora ativa não pode ser removida nem desativada. Não é um domínio: não há GPO nem login centralizado.

## Alertas (comunicados com ciência)

Aba **Alertas** do painel: título, mensagem e imagem ou vídeo opcional, para todos os computadores, uma unidade ou um computador. O alerta abre em tela cheia, sempre por cima, sem fechar no X nem no Alt+F4; o botão "Confirmar ciência" só libera depois do tempo mínimo de leitura e de marcar "Li e estou ciente". Computadores desligados recebem quando ligarem. O relatório mostra quem confirmou, quando, com qual conta do Windows e quanto tempo ficou na tela; exporta CSV. Cancelar um alerta tira ele das telas e mantém o relatório. As imagens e os vídeos ficam na pasta `alerts/` ao lado do data.json.

- **16:9 / tela cheia:** a imagem é enquadrada em 1920x1080 no envio e ocupa a tela inteira do usuário; o texto e o botão ficam num painel no canto inferior direito. Sem imagem, o texto vira um "slide" centralizado. Imagens fora de 16:9 ganham faixas escuras nas bordas.
- **Vídeo:** MP4 de até 200 MB. Cada computador baixa o vídeo antes de abrir o alerta e toca uma vez, com som, em tela cheia; no fim aparece "Ver de novo". Precisa do agente novo publicado em Implantação: os antigos recebem o alerta assim que se atualizarem.
- **Recorrência:** em "Repetir", escolha todos os dias ou dias da semana, horários fixos (um ou mais, botão "+ horário") ou um intervalo ("a cada 1 hora, das 08:00 às 18:00") e, se quiser, uma data final. Cada disparo tem seu próprio relatório (chips no topo do relatório). Os horários usam o fuso `America/Sao_Paulo` (mude com a variável `ALERT_TZ` ou `alertTz` no config.json). Um horário que passar com o servidor desligado não é disparado depois. Cancelar encerra a recorrência.
- **Histórico no app do usuário:** aba **Alertas** lista os comunicados recebidos e se já deu ciência; clicar abre de novo (só leitura, fecha normalmente).

## Limitações conhecidas

- Somente o monitor principal; ~8 fps em JPEG (bom em rede local, pesado em internet lenta).
- Ctrl+Alt+Del não pode ser enviado (use o menu Iniciar → Bloquear/Sair). Sessões RDP do PC não são atendidas, só a sessão do console.
- Teclas mortas de acento (teclado ABNT) podem não funcionar no controle remoto; digite pelo chat ou use a área de transferência.
- Máquinas, usuários e chat em `server/data.json` (arquivo único) — suficiente para algumas centenas de máquinas. Chamados em SQLite.
