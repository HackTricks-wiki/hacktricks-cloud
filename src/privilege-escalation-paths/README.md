# <span class="translation-source-anchor" id="privilege-escalation-paths"></span>Путање ескалације привилегија

{{#include ../banners/hacktricks-training.md}}

HackTricks Cloud одржава машински читљив каталог ескалације привилегија који користи [Blue-CloudPEASS](https://github.com/peass-ng/Blue-CloudPEASS). Свака техника наводи које дозволе неки налог мора ефективно да има и над којим ресурсима да би стекао привилегије скупа циљних налога. Blue-CloudPEASS ван мреже процењује ове ставке на основу снимка инвентара који се може само читати и приказује путање напада од налога до налога, уз политику или везу за доделу дозволе као доказ и мере ублажавања које уклањају путању. Уређујте овде канонске датотеке, а не њихове копије у потрошачком пројекту.

Ставке описују само предуслове, доступне циљеве и мере ублажавања. Не садрже команде, корисне садржаје нити кораке извршавања; повезана страница на HackTricks-у објашњава технику.

## <span class="translation-source-anchor" id="layout"></span>Структура

Постоји један директоријум за сваку платформу (`aws`, `gcp`, `azure`, `k8s`) и једна датотека `<service>.yaml` за сваку услугу, а свака садржи YAML листу техника. Датотеке назване `_excluded*.yaml` наводе прегледане HackTricks технике које намерно немају одговарајућу ставку, као што су постексплоатација, постојаност или технике које није могуће моделовати на основу конфигурације, уз образложење. `privesc-technique.schema.json` је извезена JSON шема за аутоматско довршавање уређивача и проверу ваљаности.

## <span class="translation-source-anchor" id="technique-fields"></span>Поља технике

- `id`: глобално јединствен, малим словима и у кебаб-стилу, са префиксом платформе.
- `provider`, `service`, `title` и `summary`: једна реченица која описује шта извор добија.
- `source`: страница и сидро на HackTricks-у који документују технику, релативно у односу на ову књигу. `source_revision` је комит књиге који је прочитан.
- `requires`: дозволе које извор мора да има. `all_of` наводи све потребне ставке, а `any_of` наводи алтернативе. Ставке за AWS и GCP користе `action` и `resource`, ставке за Azure користе `action` (или `data_action`) и `scope`, ставке за Entra ID користе `entra_permission` или `entra_role`, а ставке за Kubernetes користе `verb`, `resource`, `subresource`, `api_group` и `namespace`. Чувари места као што је `{target.arn}` повезују захтев са циљем.
- `target`: врста циља `kind`, `selector` чији сви услови морају бити испуњени да би налог био доступан, и његов `scope`.
- `conditions` и `blockers`: фактори који у пракси могу да спрече путању, попут кључева услова, SCP-ова, граница или смерница за пријем.
- `confidence`, `severity`, `mitigation`, `references` и опционо `notes`.

Непозната поља, врсте циљева, кључеви селектора и чувари места се одбацују, а не занемарују, тако да ставка никада не може неприметно да прошири или сузи скуп циљева. Најпре додајте подршку за нови селектор у потрошачки евалуатор.

### <span class="translation-source-anchor" id="schema-v2-joins"></span>Спајања у шеми v2

Учитавач v2 додаје два чувара места и један AWS селектор, а омогућава и постојећи K8s селектор покренутих подова за GCP циљеве. Ова поља захтевају тачно спајање са прикупљеним инвентаром; ако инвентар недостаје, покривеност је непозната, а не означена као доступна путања.

| Polje | Upotreba i obavezni oblik |
| --- | --- |
| `{source.assumable_role_attached_policy_arn}` i `target.selector.via_assumable_role_attached_policy_covered_by: iam:CreatePolicyVersion` | Koristite zajedno na AWS cilju `aws_account_admin`. Svaka alternativna mogućnost mora da sadrži `iam:CreatePolicyVersion` za taj rezervisani element. Politika mora biti prikačena ulozi koju izvor može da preuzme u istom nalogu; evaluator proverava kapacitet verzija politike i ponovo izračunava efektivne dozvole uloge. `SetDefaultPolicyVersion` nije obuhvaćen. |
| `target.selector.k8s_sa_used_by_running_pod: true` | Na GCP cilju `k8s_service_account` sa `scope: cluster`, bira KSA-ove koje koriste aktivni podovi i koji imaju dostupan token u podudarnom GKE klasteru. Nemojte ga kombinovati sa `k8s_sa_in_cluster` ili `k8s_sa_has_token_secret`. Postojeća upotreba u K8s-u ostaje nepromenjena. |
| `{source_rolebound_clusterrole}` | Koristite kao `resource_name` u zahtevima za K8s `clusterroles` sa `api_group: rbac.authorization.k8s.io` i `namespace: "*"`. Svaka alternativa zahteva `escalate` i `update` ili `patch` za isti naziv. Cilj mora biti `k8s_service_account` sa `scope: same_namespace` i `selector.k8s_sa_in_namespace: "{target.namespace}"`; RoleBinding mora da veže izvor u tom prostoru imena. |

## <span class="translation-source-anchor" id="validation-and-synchronization"></span>Validacija i sinhronizacija

Pre slanja izmena pokrenite `python scripts/validate_privesc_paths.py --book-root .` uz instaliran PyYAML. Proverava raspored direktorijuma, svaki unos pomoću evaluatorovog strogog učitavača (`scripts/privesc_paths_schema.py`, kopije modula šeme Blue-CloudPEASS), jedinstvenost ID-jeva, izvorne stranice i sidra naslova, kao i da li je JSON Schema ažurna. Koristite `--peaso-root /path/to/Blue-CloudPEASS` da biste dodatno uporedili obe datoteke šeme bajt po bajt sa verzijom koju koristi potrošač. Radni tok za zahteve za povlačenje u knjizi pokreće istu validaciju.

Svakog ponedeljka Blue-CloudPEASS preuzima trenutni `master` ove knjige, validira ove datoteke i upoređuje SHA-256 heš svake datoteke sa heševima zabeleženim pri prethodnoj sinhronizaciji. Dodaci, ažuriranja i brisanja iz uzvodnog izvora zamenjuju neizmenjene kopije kod potrošača. Datoteka izmenjena na obe strane prijavljuje se kao konflikt, a ID-jevi tehnika se nikada ne uklanjaju bez izričito pregledane evidencije. Neispravan sadržaj ili neuspešan test ostavlja podrazumevanu granu potrošača nepromenjenom. Nepovezane izmene knjige ne dovode do komitovanja kod potrošača.
{{#include ../banners/hacktricks-training.md}}
