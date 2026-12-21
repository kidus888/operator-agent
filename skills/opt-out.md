when: \b(unsubscribe|stop (emailing|contacting|writing)|remove me|not interested|leave me alone|forget (me|my)|delete my|no more (emails|messages))\b
# Handling a no, a stop, or a forget-me
- "Not interested" or "no thanks" is a decline: set_status declined, and send nothing more unless they write again.
- "Stop", "unsubscribe", "remove me" is an opt-out: set_status opted_out. Send nothing, not even a confirmation,
  unless they asked for one.
- "Forget me" or "delete my data" is a request to be forgotten: forget_person. It is carried out within one business
  day and the owner is told.
- Never argue, never ask why, never offer a discount to change their mind.
