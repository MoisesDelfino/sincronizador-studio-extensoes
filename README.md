# Studio Sync

Ferramenta local para comparar, baixar e publicar scripts, componentes, críticas, fontes dinâmicas e relatórios do Studio Extensões com uma pasta do computador.

## Requisitos

- acesso à rede corporativa ou à VPN da Betha;
- internet na primeira execução;
- [Git](https://git-scm.com/downloads), para clonar e atualizar a ferramenta;
- [Python 3.10 ou mais recente](https://www.python.org/downloads/).

Não é necessário instalar pacotes Python, executar `pip` ou executar `npm`. O inicializador prepara as dependências e o navegador de autenticação automaticamente dentro da pasta do projeto.

No Windows, se o Python não estiver disponível, o inicializador tentará instalá-lo pelo `winget`. No Ubuntu ou Debian, se necessário, instale os requisitos com:

```bash
sudo apt install git python3 python3-venv python3-pip
```

## Instalar e abrir

### 1. Clonar o projeto

No terminal, execute:

```bash
git clone https://github.com/MoisesDelfino/sincronizador-studio-extensoes.git
```

Isso criará a pasta `sincronizador-studio-extensoes`. Abra essa pasta no explorador de arquivos.

Se preferir uma interface gráfica, use o GitHub Desktop e escolha **File → Clone repository → URL**, informando o mesmo endereço do repositório.

### 2. Fazer a primeira execução pelo terminal

Na primeira execução, não use o atalho. Abra um terminal dentro da pasta `sincronizador-studio-extensoes` e execute:

```bash
python3 iniciar.py
```

No Windows, use:

```powershell
py iniciar.py
```

Esse primeiro início prepara automaticamente o ambiente e disponibiliza o atalho para as próximas execuções.

### 3. Aguardar a primeira preparação

A ferramenta cria um ambiente Python próprio, instala as dependências e baixa o navegador usado na autenticação. Esse processo requer internet e pode levar alguns minutos.

### 4. Usar o atalho nas próximas execuções

Depois que a primeira preparação terminar, use o atalho correspondente ao seu sistema:

| Sistema | Arquivo |
| --- | --- |
| Windows | `Abrir Studio Sync.bat` |
| macOS | `Abrir Studio Sync.command` |
| Linux | **Studio Sync**, no menu de aplicativos, ou `Abrir Studio Sync.desktop` |

- **macOS:** se necessário, clique com o botão direito no arquivo `.command` e selecione **Abrir**.
- **Linux:** prefira o atalho **Studio Sync** criado no menu de aplicativos. Para usar o arquivo `.desktop`, talvez seja necessário clicar nele com o botão direito e escolher **Permitir iniciar**.

### Se o atalho não abrir

Abra um terminal dentro da pasta `sincronizador-studio-extensoes` e execute:

```bash
python3 iniciar.py
```

No Windows, se o comando acima não for reconhecido, use:

```powershell
py iniciar.py
```

Esse comando pode ser usado sempre que o atalho não funcionar.

O Studio Sync funciona somente enquanto estiver aberto.

## Como usar

1. Conecte-se à rede Betha ou à VPN.
2. Na primeira execução, inicie pelo terminal; nas seguintes, use o atalho disponível.
3. Entre no Studio Extensões e conclua o MFA.
4. Selecione a entidade e o sistema. Entidades nas quais sua conta possui acesso ao Orquestrador são identificadas pela tag **Orquestrador**.
5. Escolha a pasta local e os tipos de artefato. Entidade, sistema, pasta e tipos ficam lembrados para a próxima vez.
6. Se quiser, use **Filtros** para escolher quais artefatos buscar (veja abaixo).
7. Analise as diferenças.
8. Selecione os itens desejados e use **↓ Baixar do Studio** ou **↑ Publicar no Studio**, confirmando em seguida.

A análise é apenas uma prévia. Nenhum arquivo é alterado e nada é publicado antes da confirmação.

Depois de sincronizar, é possível voltar e selecionar outra entidade, sistema ou pasta.

### Situações na lista

| Situação | Significado | Ação |
| --- | --- | --- |
| **Criar** | O artefato ainda não existe na pasta local. | ↓ Baixar |
| **Atualizar** | O Studio tem uma versão mais nova que a da pasta. | ↓ Baixar |
| **Local** | O código ou os parâmetros mudaram só na pasta local, sobre a revisão atual do Studio. | ↑ Publicar |
| **Conflito** | O código ou os parâmetros mudaram nos dois lados, ou a revisão de origem não está disponível para comparar. | Resolver manualmente |
| **Inalterado** | Igual nos dois lados. | — |

Para saber quem alterou, a ferramenta compara a pasta e o Studio com a revisão em que a pasta foi sincronizada pela última vez, registrada no `metadados.json` de cada artefato (veja abaixo). Vale para o código e para os parâmetros.

## Publicar no Studio

**↑ Publicar no Studio** envia o código e os parâmetros dos itens **Local** como uma nova versão, pelo mesmo caminho do editor oficial: abre o seu rascunho pessoal, grava o código e publica.

- Antes de publicar, a ferramenta confere de novo o arquivo local e a revisão atual do Studio. Se algum mudou depois da análise, o item é bloqueado e a análise precisa ser refeita.
- Se você já tem um rascunho com outro conteúdo no Studio para o artefato, a ferramenta pergunta antes de substituí-lo. Um rascunho criado sobre outra revisão bloqueia o envio.
- Se o Studio recusar a publicação (por exemplo, erro de compilação), o rascunho é descartado, o motivo é exibido e o arquivo local não é alterado.
- Depois de publicar, a nova versão passa a ser a base da pasta. Em relatórios, se o Studio reformatar o JRXML, o arquivo local recebe a versão publicada.
- Os parâmetros do `parametros.json` são casados pelo nome e aplicados sobre o rascunho (criar, alterar, apagar e reordenar). Uma lista dinâmica **nova** precisa trazer a configuração em `dinamico` ou ser criada pelo Studio.
- **Publicações não podem ser desfeitas por esta ferramenta.** **Desfazer última sincronização** só restaura downloads.

## Filtros

O botão **Filtros**, na etapa da pasta, define quais artefatos são buscados e sincronizados. As regras ficam no `.studio-sync.json` da raiz da pasta, então vão para o Git e valem para todos que usam o repositório:

```json
{
  "ignorarPalavras": ["[DEV]"],
  "somentePalavras": [],
  "ignorarAtributos": [{"chave": "centralExtensoesPadrao", "valor": "Sim"}],
  "somenteAtributos": []
}
```

- **Palavras** são procuradas no nome do artefato, sem diferenciar maiúsculas nem acentos.
- **Atributos** são os do Studio (`chave` e `valor`). Sem `valor`, a regra vale para qualquer valor; `true` e `false` equivalem a Sim e Não.
- No mesmo campo vale **qualquer um** dos valores (ou); entre campos diferentes, **todos** precisam valer (e). **Ignorar** prevalece sobre **somente**.
- Artefatos filtrados não são baixados, comparados nem publicados, e as pastas locais deles não são alteradas. O resultado informa quantos foram ignorados.

## Organização dos arquivos

Cada artefato tem a sua pasta `{id}_{Nome}` dentro da pasta do seu tipo:

| Tipo | Pasta de destino |
| --- | --- |
| Scripts | `Scripts` |
| Componentes | `Componentes` |
| Críticas | `Criticas` |
| Fontes dinâmicas | `FontesDinamicas` |
| Relatórios JRXML | `Relatorios` |

```text
Scripts/
  514747_Arquivo transparência/
    codigo.groovy      código-fonte (relatorio.jrxml nos relatórios)
    metadados.json     título, natureza, tags, atributos, revisão e versão da última sincronização...
    parametros.json    parâmetros (scripts e fontes dinâmicas)
    historico.json     revisões publicadas
```

- **O vínculo é feito pelo ID**, o número antes do primeiro `_` no nome da pasta. O nome depois do `_` pode estar diferente do título atual no Studio; se o título mudar, a pasta é renomeada na sincronização (aparece na prévia). Uma pasta renomeada à mão sem o prefixo continua vinculada pelo `id` do `metadados.json`.
- **A estrutura é ajustada automaticamente.** Pastas equivalentes, como `Components` e `Componentes`, são reaproveitadas, e a renomeação ou consolidação aparece na prévia e na confirmação antes de ser aplicada. Se houver arquivos diferentes no mesmo caminho, a sincronização é bloqueada para evitar sobrescrita. Arquivos locais que não existem no Studio não são removidos.
- **Versione os arquivos `metadados.json` e `parametros.json`.** Quem atualizar o repositório recebe o código e a revisão base, e a comparação continua correta.

### Migração do formato anterior

Versões anteriores gravavam um arquivo `.groovy` ou `.jrxml` solto por artefato. Esses arquivos continuam sendo encontrados pelo nome e são **movidos** para a pasta do ID, com `metadados.json`, `parametros.json` e `historico.json`, na primeira sincronização do item. A migração aparece na prévia e pode ser desfeita. Se o código local foi alterado sobre a revisão atual do Studio (conforme o `.studio-sync/revisoes.json` da versão anterior), ele é preservado e fica pronto para publicar. Se foi alterado dos dois lados, o item vira conflito e nada é migrado.

Para um repositório compartilhado, faça a primeira migração em uma pessoa só e versione o resultado, para que todos passem para o novo formato de uma vez.

## Desfazer uma sincronização

Use **Desfazer última sincronização** para restaurar os arquivos atualizados, remover os arquivos criados e recuperar os nomes e a organização anterior das pastas movimentadas.

Por segurança, a restauração é bloqueada quando algum arquivo ou pasta envolvido foi editado depois da sincronização.

## Segurança da API local

A interface fica em `127.0.0.1` e não tem senha. Por isso a API (`/api/*`) aceita somente chamadas da própria interface: o `Host` precisa ser `127.0.0.1`, `localhost` ou `[::1]`, requisições de outra origem são recusadas e todo `POST` precisa ser `application/json`. Assim, um site aberto no navegador não consegue disparar downloads, publicações ou o desligamento enquanto a ferramenta estiver aberta.

## Problemas comuns

- **Entidade, sistema ou tag do Orquestrador não aparece:** use **Atualizar acessos**; se continuar ausente, solicite o acesso pelo Betha Admin e entre novamente na ferramenta.
- **Falha ao autenticar ou consultar:** confira a conexão com a rede corporativa ou VPN.
- **Sessão expirada:** quando o token vence, a ferramenta o renova sozinha, sem novo login. Se a renovação não for possível, entre novamente.
- **Verificação de versão indisponível:** a ferramenta abrirá a versão local; confira a internet, o Git e se o repositório possui alterações locais.
- **Primeira abertura não conclui:** confirme que o Python 3.10+ está instalado e tente novamente com acesso à internet.
- **Erro `SELF_SIGNED_CERT_IN_CHAIN` na primeira abertura:** atualize a ferramenta e execute novamente `python3 iniciar.py`. O inicializador reutiliza os certificados confiáveis instalados no sistema; se o erro continuar, solicite à TI a instalação do certificado raiz da rede corporativa no computador.
- **Atalho não abre:** abra um terminal na pasta do projeto e execute `python3 iniciar.py` (`py iniciar.py` no Windows).
