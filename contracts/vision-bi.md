# Collecte Vision par le backend BI

Le serveur BI récupère les événements de chaque session Vision affectée à un patient. Il possède l’affectation, vérifie le centre et rattache les événements au bon trajet. Vision produit les alertes, les diagnostics et le cycle des demandes vocales Lio. L’iPhone transmet les trajets, les positions et la lecture des **clips d’alerte** au BI via `POST /tracking/batches`. La lecture d’une **réponse Lio** arrive chez Vision via le `PUT /questions/{request_id}/playback` existant. [Contrat de collecte de l’équipe](https://github.com/Mindsept/Looki---Documentation/blob/main/contracts/dashboard/collecte.md#3-vision--projection-de-suivi)

## Lire une session depuis le BI

Les trois lectures utilisent HTTPS et le Bearer serveur de Vision. Le projecteur BI lit actuellement `LOOKI_VISION_URL`, `LOOKI_VISION_SOURCE_ID` et `LOOKI_VISION_TOKEN_FILE` ou `LOOKI_VISION_TOKEN`. Le secret reste sur le serveur. L’ID configuré désigne la source dans les affectations et les checkpoints BI. Pour une nouvelle intégration, utiliser la valeur de `source_instance_id` fournie par Vision.

| Requête sous `/api/v1/sessions/{session_id}` | Valeur à exploiter |
| --- | --- |
| `GET` sur la session | Vérifier que `center_id` correspond au centre de l’affectation. |
| `GET /events?after=0&limit=100` | Tableau JSON trié par `id` croissant. `after` est exclusif, `limit` accepte 1 à 500. Le jeton opérateur donne accès aux événements Lio. Les flux mobiles et le WebSocket gardent leur journal de perception. |
| `GET /events/watermark` | Identité persistante du journal, dernier ID visible pour cette session, éventuel ID final et couverture des transitions Lio. Réservé au serveur BI et aux opérateurs. |

Avec une session déjà affectée et le Bearer exporté dans l’environnement du serveur, ces commandes lisent les données nécessaires.

```sh
curl --fail-with-body -sS -H "Authorization: Bearer ${LOOKI_VISION_TOKEN}" \
  "${LOOKI_VISION_URL}/api/v1/sessions/${SESSION_ID}/events/watermark"
curl --fail-with-body -sS -H "Authorization: Bearer ${LOOKI_VISION_TOKEN}" \
  "${LOOKI_VISION_URL}/api/v1/sessions/${SESSION_ID}/events?after=0&limit=100"
```

## Événements et indicateurs

Chaque entrée durable porte `id`, `session_id`, `type`, `timestamp` et `payload`. L’ID est global dans une instance et progresse dans l’ordre de commit du POC à un seul processus. Un saut entre deux IDs d’une session est normal. Les dates sont en UTC. Pour une alerte, l’instant d’observation de la scène est `payload.captured_at`. Pour la demande et ses transitions, utiliser `payload.requested_at` pour retrouver le trajet de l’admission, y compris si la réponse arrive après sa fin.

| Type Vision | Traitement côté BI |
| --- | --- |
| `alert.proximity` | Compter une émission par `(source_instance_id, id)`. Lire `nearest_distance_m` et la `distance_source` de la première détection, triée par distance sur les nouveaux événements. Conserver `provider`, `simulated` et `captured_at`. Pour les anciennes alertes, rechercher la détection qui porte la distance minimale. |
| `alert.possible_proximity` | Compter une émission en conservant ce type exact. La vigilance visuelle peut être émise avec une distance incertaine. |
| `frame.analyzed`, `frame.depth_analyzed`, `analysis.failed`, `depth.failed` | Diagnostics de qualité du traitement. |
| `session.state` | État technique de la session. La clôture peut précéder une dernière analyse de profondeur. |
| `answer` | Compteur historique de réponses de diagnostic persistées, dédupliqué par demande. |
| `question.accepted` | Créer exactement une `assistance_requested` par `(source_instance_id, session_id, request_id)`. Une demande admise reste comptée si la génération échoue ou si la scène est indisponible. Un refus avant admission produit zéro événement. |
| `question.generation` | Mettre à jour la demande. `status` vaut `generating`, `completed`, `failed`, `cancelled` ou `unavailable`. Une génération terminée atteste que la réponse a été produite. |
| `question.playback` | Enregistrer le rapport de lecture reçu de l’iPhone. Il fournit `sequence`, `state` (`playing`, `finished`, `interrupted`), `measurement` et `position_ms`. Cette position est nullable si la mesure est indisponible. En l’absence de rapport, la lecture reste inconnue. |
| `question.snapshot` | Dernier état connu d’une demande antérieure à la migration, avec `status` et `playback` éventuellement nul. Il complète l’admission historique déjà exportée. |

Chaque `question.*` porte `schema_version: 1`, `request_id`, `requested_at` et `simulated`. Ce dernier champ décrit les images de contexte : `true` si au moins une est simulée, `false` si toutes sont identifiées comme réelles, `null` si la provenance est inconnue ou la scène absente. Les valeurs transmises sont limitées aux identifiants, aux états et aux mesures ci-dessus. Le `timestamp` d’une lecture est l’instant où Vision enregistre le rapport mobile. [Schéma JSON des quatre événements](vision-bi-events.schema.json)

```json
{
  "id": 56,
  "session_id": "2bb2d7a6-3e66-4845-bf7c-8e03fa547e0e",
  "type": "question.playback",
  "timestamp": "2026-11-28T10:00:04Z",
  "payload": {
    "schema_version": 1,
    "request_id": "83f9a95d-4f97-436b-8e93-2271c3f1eca4",
    "requested_at": "2026-11-28T10:00:01Z",
    "simulated": false,
    "sequence": 2,
    "state": "finished",
    "measurement": "measured",
    "position_ms": 860
  }
}
```

L’admission et son événement sont écrits dans la même transaction. Chaque changement de génération ou rapport de lecture accepté est également journalisé avec sa mutation métier. Une répétition HTTP identique renvoie la ressource déjà enregistrée. La contrainte SQL d’unicité par demande et transition protège l’export. Chaque transition a son propre ID de journal, ce qui préserve le curseur historique du BI.

## Reprendre la collecte et établir la complétude

```json
{
  "source_instance_id": "5ea2ae67-5e85-4ccc-80df-3d4872674478",
  "session_id": "2bb2d7a6-3e66-4845-bf7c-8e03fa547e0e",
  "latest_event_id": 58,
  "final_event_id": 58,
  "audio_transition_history_complete": true
}
```

1. Pour chaque affectation autorisée, vérifier l’identité de la source et le centre. Si le BI utilise déjà un alias de source, établir sa correspondance avec l’UUID du journal en conservant l’historique des affectations et des checkpoints.
2. Relire à partir du dernier ID traité. Valider la projection ou la quarantaine et le checkpoint dans une même transaction BI. Une reprise peut rejouer une page entière. La déduplication technique utilise `(source_instance_id, id)`.
3. Une page vide signifie que le lecteur est à jour à cet instant. `final_event_id` reste nul tant que la session est active, qu’une image ou une profondeur est en attente ou en traitement, ou qu’un appel ou une sortie audio reste ouvert. Après la clôture et la fin des traitements, il devient stable.
4. Une session est entièrement parcourue une fois que le checkpoint de cette source atteint son `final_event_id`. Pour un total complet par trajet, vérifier toutes les sessions affectées, la couverture des données concernées et les événements en quarantaine. `audio_transition_history_complete` indique si Vision a journalisé les transitions Lio depuis le début de la session, indépendamment du retard de lecture du BI.
5. Une purge administrative effectuée depuis cette migration renvoie `410 event_history_purged` sur les trois lectures opérateur. Vision garde l’UUID de session et la date de purge. Si la collecte était incomplète, afficher « historique indisponible ». Un `404 session_not_found` désigne un UUID inconnu, ce qui couvre aussi les suppressions antérieures à cette migration. Une erreur réseau laisse le checkpoint en place pour le prochain essai.

L’UUID source survit aux redémarrages et aux purges ordinaires. Une base neuve reçoit un UUID neuf. Si une sauvegarde PostgreSQL est restaurée en arrière et peut réutiliser des IDs déjà lus, arrêter le projecteur et les écritures, affecter une nouvelle identité avec `UPDATE journal_source SET instance_id = gen_random_uuid() WHERE id = 1 RETURNING instance_id`, puis réconcilier la nouvelle source et ses affectations dans le BI avant de reprendre.

## Migration et raccordement du dashboard

Au démarrage, Compose applique la migration Alembic `f140b1e3a029`. Pour chaque demande encore conservée, elle ajoute `question.accepted` à sa date d’admission et `question.snapshot` à sa dernière mise à jour, avec de nouveaux IDs après le journal existant. Le BI peut les récupérer depuis son checkpoint habituel. Toutes les sessions présentes avant la migration ont `audio_transition_history_complete=false`, car certaines transitions intermédiaires sont irrécupérables.

Le projecteur BI examiné sur `main` reconnaît les alertes, les réponses historiques et une partie des diagnostics. Il place actuellement les quatre nouveaux types `question.*`, ainsi que `session.state` et `depth.failed`, en quarantaine. Côté BI, ajouter le traitement des types ci-dessus, lire le watermark et rejouer la quarantaine sur les sessions concernées. Le projecteur avance son checkpoint même pour un type inconnu. [Projecteur BI examiné](https://github.com/Mindsept/Looki-Dashboard/blob/49094f0678bce5294ce1fd52f1139e79e89cf6c1/backend/looki/projection.py)
