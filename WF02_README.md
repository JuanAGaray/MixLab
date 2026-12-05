# WF02 — Funnel Tracking & Lead Management

Flujo de n8n independiente de WF01. No envía WhatsApp, no arma el inbox y no cambia el esquema de Supabase.

## 1. Objetivo

Cuando se inserta una fila en `public.n8n_messages`, este flujo abre o actualiza una oportunidad comercial por conversación de WhatsApp.

- Un mensaje entrante sin oportunidad crea una en etapa `new_lead` y estado `open`, y registra un solo evento de embudo.
- Un mensaje entrante con oportunidad ya creada solo anota la última actividad. No cambia etapa, estado, montos ni datos del evento.
- Un mensaje saliente o automático no crea ni actualiza oportunidades.

La clave de una sola oportunidad por conversación es `external_id = wf02-conversation-{conversation_id}`.

## 2. Arquitectura

```text
Webhook — Supabase Messages
  -> Normalize Funnel Event
    -> IF — Incoming Message
         true  -> Find Opportunity
                    -> IF — Opportunity Exists
                         true  -> Prepare Activity Update -> Update Opportunity Activity
                         false -> Create Opportunity
                                    éxito -> Register Funnel Event
                                    error (clave duplicada) -> Recover Existing Opportunity
                                       -> IF — Recovered Opportunity
                                            true -> Prepare Activity Update -> Update Opportunity Activity
         false -> fin (saliente, automático o sin ids)
```

`Prepare Activity Update`, `Recover Existing Opportunity` e `IF — Recovered Opportunity` no están en la lista mínima del encargo. Hacen falta para mezclar el JSON de metadata sin borrarlo y para que un reintento del webhook no duplique el evento `new_lead`.

## 3. Nodos

| Nodo | Qué hace |
| --- | --- |
| Webhook — Supabase Messages | POST `wf02-funnel-tracking`. Responde de inmediato. Sin autenticación en esta versión. |
| Normalize Funnel Event | Lee el body de Supabase (`type`, `table`, `record`) o un registro directo. Si no es un INSERT de `n8n_messages` o faltan ids, el flujo se detiene. |
| IF — Incoming Message | Sigue solo si `is_incoming` es true, `is_automated` no es true, y hay `customer_id` y `conversation_id`. |
| Find Opportunity | Busca `n8n_opportunities.external_id = wf02-conversation-{conversation_id}`. |
| IF — Opportunity Exists | Exige un `id` real. Un `{}` vacío no cuenta. |
| Create Opportunity | Crea la oportunidad en `new_lead` / `open` / `COP`. No infiere fecha, ciudad, invitados ni precio. No marca al contacto como cliente. |
| Prepare Activity Update | Copia la metadata existente y agrega último mensaje. |
| Update Opportunity Activity | Guarda solo `metadata` y `updated_at`. |
| Register Funnel Event | Solo después de un insert exitoso. `previous_stage` queda null. `changed_by` = `WF02`. |
| Recover Existing Opportunity | Si el insert choca con la clave única, vuelve a leer esa oportunidad y actualiza actividad, sin otro evento de embudo. |

## 4. Tablas

Solo lectura o escritura sobre tablas ya creadas:

- `n8n_messages` (lectura del webhook; no escribe)
- `n8n_opportunities` (busca, crea, actualiza metadata)
- `n8n_funnel_events` (un insert inicial)

No usa `n8n_customers` ni `n8n_conversations` en este flujo. Los ids ya vienen en el mensaje que guardó WF01.

## 5. Credenciales

Cada nodo Supabase usa la credencial que ya existe en el n8n de WF01:

- Tipo: Supabase API
- Nombre: `Supabase account`
- Id exportado desde WF01: `RSF8agaZERNTSIOv`

Nodos que la necesitan: Find Opportunity, Create Opportunity, Update Opportunity Activity, Recover Existing Opportunity, Register Funnel Event.

No hay API keys, service role ni contraseñas dentro del JSON.

## 6. Webhook de Supabase

En Supabase → Database → Webhooks, crea un webhook:

- Tabla: `public.n8n_messages`
- Eventos: solo Insert
- Método: POST
- URL: `https://<tu-n8n>/webhook/wf02-funnel-tracking`
- Cabeceras: ninguna obligatoria en esta versión

El flujo debe estar activo en n8n para que la URL de producción responda. La URL de prueba es `https://<tu-n8n>/webhook-test/wf02-funnel-tracking`.

## 7. Importar

1. En n8n: Workflows → Import from file.
2. Elige `WF02_Funnel_Tracking_Lead_Management.json`.
3. No actives el flujo hasta asignar la credencial si n8n la marca como faltante.
4. Actívalo.

WF01 no se toca.

## 8. Credencial después de importar

Si algún nodo Supabase queda en rojo:

1. Ábrelo.
2. Credential: `Supabase account` (la misma de WF01).
3. Guarda el flujo.

## 9. Probar un mensaje entrante

Inserta, o deja que WF01 inserte, una fila en `n8n_messages` con `is_incoming = true`, `is_automated = false`, y `customer_id` y `conversation_id` que ya existan.

Si esa conversación no tiene oportunidad `wf02-conversation-{id}`:

- 1 fila en `n8n_opportunities` con `current_stage = new_lead` y `status = open`.
- 1 fila en `n8n_funnel_events` con `new_stage = new_lead` y `changed_by = WF02`.

## 10. Probar un mensaje saliente

`is_incoming = false`. El IF se va por la salida false. No hay oportunidad nueva ni update.

## 11. Probar un reintento

Vuelve a enviar el mismo POST del webhook, o inserta otro mensaje entrante en la misma conversación.

- Sigue habiendo una sola oportunidad con ese `external_id`.
- La etapa no cambia.
- No aparece un segundo evento `new_lead`.
- `metadata.last_message_id` pasa a ser el mensaje nuevo.

Si dos entregas crean a la vez y la segunda choca con la clave única, la salida de error de Create Opportunity recupera la fila y actualiza actividad, sin otro evento inicial.

## 12. Resultados esperados

| Prueba | Resultado |
| --- | --- |
| A. Entrante, sin oportunidad | 1 oportunidad `new_lead` / `open` y 1 evento inicial |
| B. Entrante, oportunidad existente | Sin oportunidad nueva. Metadata de actividad actualizada. Etapa igual. Sin evento duplicado |
| C. Saliente | Nada |
| D. Saliente o entrante con `is_automated = true` | Nada |
| E. Webhook repetido | Sin oportunidad duplicada y sin evento inicial duplicado |
| F. Mismo cliente, otra conversación | Otra oportunidad. El `external_id` cambia porque cambia `conversation_id` |

## 13. Limitaciones

- Una oportunidad principal por conversación. Varios eventos en el mismo chat no se separan.
- No cambia de etapa sola. No marca ganada ni perdida. No cotiza, no cobra, no crea servicio.
- No clasifica al contacto como cliente.
- No filtra grupos. Si WF01 sigue guardando mensajes `@g.us`, este flujo les abre oportunidad. El corte de grupos va en WF01, antes de insertar.
- El webhook no lleva autenticación. Conviene añadir un header secreto antes de dejarlo público.
- Versiones de nodo tomadas de WF01: Webhook 2.2, Code 2, IF 2.4, Supabase 1.

## 14. Si algo falla

- El flujo no arranca: tiene que estar Active y la URL debe ser `/webhook/wf02-funnel-tracking`, no la de prueba, salvo que estés escuchando el test.
- No crea oportunidad: revisa que el mensaje sea entrante, no automático, y que `customer_id` y `conversation_id` no vengan null.
- Error de credencial: vuelve a elegir `Supabase account` en los nodos Supabase.
- Error de clave duplicada y el flujo se detiene: en Create Opportunity activa "On Error → Continue using error output". El JSON ya trae `onError: continueErrorOutput`.
- Se duplica el evento `new_lead`: Register Funnel Event solo debe salir de la rama de éxito de Create Opportunity, nunca de Update.
