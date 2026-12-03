# <span class="translation-source-anchor" id="privilege-escalation-paths"></span>Voorregte-eskalasiepaaie

{{#include ../banners/hacktricks-training.md}}

HackTricks Cloud onderhou die masjienleesbare katalogus van voorregte-eskalasie wat deur [Blue-CloudPEASS](https://github.com/peass-ng/Blue-CloudPEASS) gebruik word. Elke tegniek spesifiseer watter toestemmings ’n prinsipaal effektief moet hê, en op watter hulpbronne, om die voorregte van ’n stel teikenprinsipale te verkry. Blue-CloudPEASS evalueer hierdie inskrywings vanlyn aan die hand van ’n leesalleen-inventarisopname en teken aanvalspaaie van prinsipaal tot prinsipaal uit, met die toestemmingsbeleid of binding wat dit verleen as bewys, asook die versagting wat die pad verwyder. Wysig die kanonieke lêers hier, eerder as die kopieë in die verbruiker.

Inskrywings beskryf slegs voorvereistes, die bereikbare teikens en die versagting. Hulle bevat geen opdragte, loonvragte of uitvoerstappe nie; die gekoppelde HackTricks-bladsy verduidelik die tegniek.

## <span class="translation-source-anchor" id="layout"></span>Uitleg

Daar is een gids per platform (`aws`, `gcp`, `azure`, `k8s`) en een `<service>.yaml` lêer per diens, elk met ’n YAML-lys van tegnieke. Lêers met die naam `_excluded*.yaml` bevat ’n lys van nagegane HackTricks-tegnieke waarvoor daar doelbewus geen inskrywing is nie, soos uitbuiting ná kompromittering, volharding of tegnieke wat nie uit konfigurasie gemodelleer kan word nie, met die rede daarvoor. `privesc-technique.schema.json` is die uitgevoerde JSON-skema vir redigeerderaanvulling en -validering.

## <span class="translation-source-anchor" id="technique-fields"></span>Tegniekvelde

- `id`: wêreldwyd uniek, kleinletters en kebabvorm, met die platform as voorvoegsel.
- `provider`, `service`, `title` en `summary`: een sin wat beskryf wat die bron verkry.
- `source`: die HackTricks-bladsy en anker wat die tegniek dokumenteer, relatief tot hierdie boek. `source_revision` is die boekcommit wat gelees is.
- `requires`: die toestemmings wat die bron moet hê. `all_of` lys elke vereiste item, en `any_of` lys alternatiewe. AWS- en GCP-items gebruik `action` en `resource`, Azure-items gebruik `action` (of `data_action`) en `scope`, Entra ID-items gebruik `entra_permission` of `entra_role`, en Kubernetes-items gebruik `verb`, `resource`, `subresource`, `api_group` en `namespace`. Plekhouers soos `{target.arn}` bind ’n vereiste aan die teiken.
- `target`: die teiken se `kind`, ’n `selector` waarvan al die voorwaardes nagekom moet word sodat ’n prinsipaal bereikbaar is, en die teiken se `scope`.
- `conditions` en `blockers`: wat die pad in die praktyk kan verhinder, soos voorwaardesleutels, SCP’s, grense of toelatingsbeleide.
- `confidence`, `severity`, `mitigation`, `references` en opsionele `notes`.

Onbekende velde, teikentipes, selektorsleutels en plekhouers word verwerp eerder as geïgnoreer, sodat ’n inskrywing nooit ongemerk sy teikenstel kan uitbrei of verklein nie. Voeg eers ondersteuning vir ’n nuwe selektor by die verbruiker se evalueerder.

### <span class="translation-source-anchor" id="schema-v2-joins"></span>Skemaverbindinge v2

Die v2-laaier voeg twee plekhouers en een AWS-selektor by, en laat die bestaande K8s-selektor vir lopende peule op GCP-teikens toe. Hierdie velde vereis ’n presiese verbinding met die versamelde inventaris; as inventaris ontbreek, is dekking onbekend, nie ’n bereikbare pad nie.

| Veld | Gebruik en vereiste vorm |
| --- | --- |
| `{source.assumable_role_attached_policy_arn}` en `target.selector.via_assumable_role_attached_policy_covered_by: iam:CreatePolicyVersion` | Gebruik saam op ’n AWS `aws_account_admin`-teiken. Elke vereiste-alternatief moet `iam:CreatePolicyVersion` op daardie plekhouer insluit. Die beleid moet aan ’n rol gekoppel wees wat die bron in dieselfde rekening kan aanneem; die evalueerder kontroleer die kapasiteit vir beleidsweergawes en bereken die rol se effektiewe toestemmings weer. `SetDefaultPolicyVersion` word nie gedek nie. |
| `target.selector.k8s_sa_used_by_running_pod: true` | Op ’n GCP `k8s_service_account`-teiken met `scope: cluster` kies dit KSA’s wat deur lopende peule gebruik word en ’n beskikbare token in die ooreenstemmende GKE-kluster het. Moenie dit met `k8s_sa_in_cluster` of `k8s_sa_has_token_secret` kombineer nie. Bestaande K8s-gebruik bly onveranderd. |
| `{source_rolebound_clusterrole}` | Gebruik dit as `resource_name` op K8s-`clusterroles`-vereistes met `api_group: rbac.authorization.k8s.io` en `namespace: "*"`. Elke alternatief vereis `escalate` en `update` of `patch` op dieselfde naam. Die teiken moet ’n `k8s_service_account` wees met `scope: same_namespace` en `selector.k8s_sa_in_namespace: "{target.namespace}"`; ’n RoleBinding moet die bron in daardie naamruimte bind. |

## <span class="translation-source-anchor" id="validation-and-synchronization"></span>Validasie en sinchronisering

Voer `python scripts/validate_privesc_paths.py --book-root .` met PyYAML geïnstalleer uit voordat jy veranderinge indien. Dit kontroleer die gidsuitleg, elke inskrywing met die evalueerder se streng laaier (`scripts/privesc_paths_schema.py`, ’n kopie van die Blue-CloudPEASS-skemamodule), unieke ID’s, bronbladsye en opskrifankers, en of die JSON Schema op datum is. Gebruik `--peaso-root /path/to/Blue-CloudPEASS` om ook albei skemalêers byte vir byte met die verbruiker te vergelyk. Die boek se werkvloei vir trekversoeke voer dieselfde validering uit.

Elke Maandag haal Blue-CloudPEASS die huidige `master` van hierdie boek uit, valideer hierdie lêers en vergelyk elke lêer se SHA-256-hash met die hashes wat tydens die vorige sinchronisering aangeteken is. Byvoegings, opdaterings en skrappings stroomop vervang onveranderde verbruikerskopieë. ’n Lêer wat aan albei kante verander is, word as ’n konflik aangemeld, en tegniek-ID’s word nooit sonder ’n uitdruklike, nagegane grootboek geskrap nie. Ongeldige inhoud of ’n mislukte toets laat die verbruiker se verstektak onveranderd. Onverwante veranderinge aan die boek lewer geen verbintenis vir die verbruiker op nie.
{{#include ../banners/hacktricks-training.md}}
