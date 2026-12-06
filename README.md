# Chaînes TV gratuites — liste testée chaque nuit

Liste courte de chaînes **gratuites et officielles** (source : [iptv-org](https://github.com/iptv-org/iptv)),
testée chaque nuit avec `ffprobe` (H.264/HEVC + AAC). Une chaîne en échec deux nuits de suite
sort de la liste ; elle revient dès qu'elle marche.

| Fichier publié | Usage |
|---|---|
| `chaines.m3u` | VLC et lecteurs IPTV (qualité d'origine, adaptative) |
| `chaines-720.m3u` | petit écran ou Wi-Fi faible : variantes ≤ 720p et ≤ 3,5 Mb/s seulement |
| `chaines.json` | `[{nom, groupe, url}]` |
| `epg.xml` | guide des programmes XMLTV (partiel) |
| `etat.json` | résultat du dernier test |

Ajouter ou retirer une chaîne : modifier `chaines.source.json`. `"garder": true` = ne jamais retirer
(flux visible seulement depuis certains pays). Aucune chaîne payante rediffusée, aucune chaîne adulte.
