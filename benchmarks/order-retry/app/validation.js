export function validOrder(body) {
  return [body?.requestId, body?.sku].every(
    value => typeof value === 'string' && value.trim().length > 0
  );
}
