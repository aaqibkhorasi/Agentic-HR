// The API returns hours as an exact decimal string such as "8.00". Show it as is, never divide.
export function hoursText(value) {
  return `${value} h`;
}
