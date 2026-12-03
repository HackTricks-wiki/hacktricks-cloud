# <span class="translation-source-anchor" id="privilege-escalation-paths"></span>Percorsi di escalation dei privilegi

{{#include ../banners/hacktricks-training.md}}

HackTricks Cloud gestisce il catalogo leggibile dalle macchine dei percorsi di escalation dei privilegi utilizzato da [Blue-CloudPEASS](https://github.com/peass-ng/Blue-CloudPEASS). Ogni tecnica specifica quali autorizzazioni un principal deve possedere effettivamente e su quali risorse per ottenere i privilegi di un insieme di principal di destinazione. Blue-CloudPEASS valuta queste voci offline rispetto a uno snapshot di inventario in sola lettura e traccia i percorsi di attacco da un principal all’altro, indicando come prova la policy o il binding che concede l’autorizzazione e la mitigazione che elimina il percorso. Modifica qui i file canonici, non le copie presenti nel consumer.

Le voci descrivono solo i prerequisiti, le destinazioni raggiungibili e la mitigazione. Non contengono comandi, payload o passaggi di esecuzione; la pagina HackTricks collegata illustra la tecnica.

## <span class="translation-source-anchor" id="layout"></span>Struttura

È presente una directory per ogni piattaforma (`aws`, `gcp`, `azure`, `k8s`) e un file `<service>.yaml` per ogni servizio, ciascuno contenente un elenco YAML di tecniche. I file denominati `_excluded*.yaml` elencano le tecniche HackTricks esaminate che intenzionalmente non hanno una voce, ad esempio quelle di post-sfruttamento, persistenza o non modellabili a partire dalla configurazione, insieme al motivo. `privesc-technique.schema.json` è lo schema JSON esportato per il completamento e la convalida nell’editor.

## <span class="translation-source-anchor" id="technique-fields"></span>Campi delle tecniche

- `id`: univoco globalmente, in minuscolo e in kebab-case, con prefisso corrispondente alla piattaforma.
- `provider`, `service`, `title` e `summary`: una frase che descrive ciò che ottiene la fonte.
- `source`: la pagina HackTricks e l’ancora che documentano la tecnica, relative a questo libro. `source_revision` è il commit del libro consultato.
- `requires`: le autorizzazioni che la fonte deve possedere. `all_of` elenca tutti gli elementi richiesti, mentre `any_of` elenca le alternative. Le voci AWS e GCP usano `action` e `resource`; quelle Azure usano `action` (o `data_action`) e `scope`; quelle Entra ID usano `entra_permission` o `entra_role`; quelle Kubernetes usano `verb`, `resource`, `subresource`, `api_group` e `namespace`. Segnaposto come `{target.arn}` associano un requisito alla destinazione.
- `target`: il `kind` della destinazione, un `selector` le cui condizioni devono essere tutte soddisfatte affinché un principal sia raggiungibile e il relativo `scope`.
- `conditions` e `blockers`: ciò che potrebbe impedire concretamente il percorso, ad esempio chiavi di condizione, SCP, boundary o policy di ammissione.
- `confidence`, `severity`, `mitigation`, `references` e `notes` facoltative.

I campi, i tipi di destinazione, le chiavi dei selettori e i segnaposto sconosciuti vengono rifiutati, anziché ignorati, così una voce non può mai ampliare o restringere silenziosamente l’insieme delle destinazioni. Aggiungi prima il supporto per un nuovo selettore al valutatore del consumer.

### <span class="translation-source-anchor" id="schema-v2-joins"></span>Join dello schema v2

Il loader v2 aggiunge due segnaposto e un selettore AWS e consente di usare il selettore esistente di K8s per i pod in esecuzione con le destinazioni GCP. Questi campi richiedono una corrispondenza esatta con l’inventario raccolto; se l’inventario manca, la copertura risulta sconosciuta, non viene indicato un percorso raggiungibile.

| Campo | Uso e forma richiesta |
| --- | --- |
| `{source.assumable_role_attached_policy_arn}` e `target.selector.via_assumable_role_attached_policy_covered_by: iam:CreatePolicyVersion` | Da usare insieme su una destinazione AWS `aws_account_admin`. Ogni alternativa dei requisiti deve includere `iam:CreatePolicyVersion` su quel segnaposto. La policy deve essere associata a un ruolo che la sorgente può assumere nello stesso account; il valutatore verifica la capacità di versionamento della policy e ricalcola le autorizzazioni effettive del ruolo. `SetDefaultPolicyVersion` non è incluso. |
| `target.selector.k8s_sa_used_by_running_pod: true` | Su una destinazione GCP `k8s_service_account` con `scope: cluster`, seleziona i KSA usati dai pod in esecuzione con un token disponibile nel cluster GKE corrispondente. Non combinarlo con `k8s_sa_in_cluster` o `k8s_sa_has_token_secret`. L'uso K8s esistente non cambia. |
| `{source_rolebound_clusterrole}` | Usare come `resource_name` nei requisiti K8s `clusterroles` con `api_group: rbac.authorization.k8s.io` e `namespace: "*"`. Ogni alternativa richiede `escalate` e `update` oppure `patch` sullo stesso nome. La destinazione deve essere un `k8s_service_account` con `scope: same_namespace` e `selector.k8s_sa_in_namespace: "{target.namespace}"`; un RoleBinding deve associare la sorgente in tale namespace. |

## <span class="translation-source-anchor" id="validation-and-synchronization"></span>Convalida e sincronizzazione

Prima di inviare modifiche, eseguire `python scripts/validate_privesc_paths.py --book-root .` con PyYAML installato. Verifica la struttura delle directory, ogni voce con il caricatore rigoroso del valutatore (`scripts/privesc_paths_schema.py`, una copia del modulo di schema di Blue-CloudPEASS), gli ID univoci, le pagine sorgente e i riferimenti ai titoli, e che lo schema JSON sia aggiornato. Usare `--peaso-root /path/to/Blue-CloudPEASS` per confrontare anche byte per byte entrambi i file di schema con quelli del consumer. Il flusso di lavoro delle pull request del libro esegue la stessa convalida.

Ogni lunedì, Blue-CloudPEASS esegue il checkout del `master` attuale di questo libro, convalida questi file e confronta l'hash SHA-256 di ciascun file con quelli registrati durante la sincronizzazione precedente. Le aggiunte, gli aggiornamenti e le eliminazioni upstream sostituiscono le copie invariate del consumer. Se un file è stato modificato da entrambe le parti, viene segnalato un conflitto; gli ID delle tecniche non vengono mai eliminati senza un registro esplicito sottoposto a revisione. Contenuti non validi o un test non superato lasciano invariato il ramo predefinito del consumer. Le modifiche non correlate al libro non generano commit nel consumer.
{{#include ../banners/hacktricks-training.md}}
