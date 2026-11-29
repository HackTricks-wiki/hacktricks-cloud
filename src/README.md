# HackTricks Cloud

<figure><img src="images/cloud.gif" alt=""><figcaption></figcaption></figure>

_Logotipe i animacije za Hacktricks dizajnirao je_ [_@ppieranacho_](https://www.instagram.com/ppieranacho/)_._<sup>[[1]](#references)</sup>

### Pokretanje HackTricks Cloud lokalno

Tok postupka u nastavku prati Git-ove dokumentovane operacije `clone`, `checkout` i `pull`, kao i objavljene jezičke grane repozitorijuma i postavku kontejnera.<sup>[[2]](#references)[[3]](#references)[[8]](#references)[[9]](#references)[[10]](#references)</sup>

```bash
# Download latest version of hacktricks cloud
git clone https://github.com/HackTricks-wiki/hacktricks-cloud

# Select the language you want to use
export HT_LANG="master" # Leave master for English
# "af" for Afrikaans
# "de" for German
# "el" for Greek
# "es" for Spanish
# "fr" for French
# "hi" for Hindi
# "it" for Italian
# "ja" for Japanese
# "ko" for Korean
# "pl" for Polish
# "pt" for Portuguese
# "sr" for Serbian
# "sw" for Swahili
# "tr" for Turkish
# "uk" for Ukrainian
# "vi" for Vietnamese
# "zh" for Chinese

# Run the docker container indicating the path to the hacktricks-cloud folder
docker run -d --rm --platform linux/amd64 -p 3377:3000 --name hacktricks_cloud -v $(pwd)/hacktricks-cloud:/app ghcr.io/hacktricks-wiki/hacktricks-cloud/translator-image bash -c "mkdir -p ~/.ssh && ssh-keyscan -H github.com >> ~/.ssh/known_hosts && cd /app && git checkout $HT_LANG && git pull && MDBOOK_PREPROCESSOR__HACKTRICKS__ENV=dev mdbook serve --hostname 0.0.0.0"
```

Komanda kontejnera prati dokumentovani Docker `run` interfejs i koristi mdBook HTTP server za pregled; repozitorijum mapira port 3000 kontejnera na lokalni port 3377.<sup>[[4]](#references)[[5]](#references)[[7]](#references)</sup>

Vaša lokalna kopija HackTricks Cloud biće **dostupna na [http://localhost:3377](http://localhost:3377)** za minut.<sup>[[2]](#references)</sup>

Alternativno, ako imate Docker Compose, pokrenite ovo iz korena repozitorijuma:<sup>[[2]](#references)[[6]](#references)</sup>

```bash
docker compose up
```

Bundled `docker-compose.yml` služi vašu trenutno checkout-ovanu granu na [http://localhost:3377](http://localhost:3377), uz automatsko ponovno učitavanje.<sup>[[2]](#references)[[6]](#references)[[7]](#references)</sup>

### **Pentesting CI/CD metodologija**

**U HackTricks CI/CD metodologiji pronaći ćete kako da izvršite pentesting infrastrukture povezane sa CI/CD aktivnostima.** Pročitajte sledeću stranicu za **uvod:**<sup>[[11]](#references)</sup>

[pentesting-ci-cd-methodology.md](pentesting-ci-cd/pentesting-ci-cd-methodology.md)

### Pentesting Cloud metodologija

**U HackTricks Cloud metodologiji pronaći ćete kako da izvršite pentesting cloud okruženja.** Pročitajte sledeću stranicu za **uvod:**<sup>[[12]](#references)</sup>

[pentesting-cloud-methodology.md](pentesting-cloud/pentesting-cloud-methodology.md)

### Licenca i odricanje od odgovornosti

**Pogledajte:**<sup>[[13]](#references)</sup>

[HackTricks Values & FAQ](https://app.gitbook.com/s/-L_2uGJGU7AVNRcqRvEi/welcome/hacktricks-values-and-faq)

### Github statistika

![HackTricks Cloud Github statistika](https://repobeats.axiom.co/api/embed/1dfdbb0435f74afa9803cd863f01daac17cda336.svg)<sup>[[14]](#references)</sup>

## <span class="translation-source-anchor" id="references"></span>Литература

- [1] [Nacho Piera (@ppieranacho) na Instagramu](https://www.instagram.com/ppieranacho/)
- [2] [HackTricks-wiki/hacktricks-cloud repozitorijum](https://github.com/HackTricks-wiki/hacktricks-cloud)
- [3] [HackTricks Cloud grane](https://github.com/HackTricks-wiki/hacktricks-cloud/branches/all)
- [4] [HackTricks Cloud docker-compose.yml](https://github.com/HackTricks-wiki/hacktricks-cloud/blob/master/docker-compose.yml)
- [5] [Referenca za pokretanje Docker kontejnera](https://docs.docker.com/reference/cli/docker/container/run/)
- [6] [Referenca za Docker Compose up](https://docs.docker.com/reference/cli/docker/compose/up/)
- [7] [Komanda mdBook serve](https://rust-lang.github.io/mdBook/cli/serve.html)
- [8] [Git clone dokumentacija](https://git-scm.com/docs/git-clone)
- [9] [Git checkout dokumentacija](https://git-scm.com/docs/git-checkout)
- [10] [Git pull dokumentacija](https://git-scm.com/docs/git-pull)
- [11] [HackTricks CI/CD metodologija za pentesting](https://github.com/HackTricks-wiki/hacktricks-cloud/blob/master/src/pentesting-ci-cd/pentesting-ci-cd-methodology.md)
- [12] [HackTricks Cloud metodologija za pentesting](https://github.com/HackTricks-wiki/hacktricks-cloud/blob/master/src/pentesting-cloud/pentesting-cloud-methodology.md)
- [13] [HackTricks Values & FAQ](https://book.hacktricks.wiki/en/welcome/hacktricks-values-and-faq.html)
- [14] [Grafikon statistike za HackTricks Cloud na Repobeats-u](https://repobeats.axiom.co/api/embed/1dfdbb0435f74afa9803cd863f01daac17cda336.svg)

{{#include ./banners/hacktricks-training.md}}
