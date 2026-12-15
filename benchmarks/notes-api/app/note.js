export function validText(body) {
  return typeof body === 'object' && body !== null && typeof body.text === 'string'
    && body.text.length > 0 && body.text.length <= 1000;
}
