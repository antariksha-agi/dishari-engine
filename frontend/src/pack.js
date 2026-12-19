// The KCC & Agri pack. The API has no notion of a pack, so the console holds this fixed list.
// It is a draft: the list is the console's choice, not a product from the source index.

export const PACK = {
  title: 'KCC & Agri pack',
  draft: true,
  schemes: ['rbi-11', 'rbi-12-a1'],
};

export const PACK_LABEL = `${PACK.title} (draft)`;

export function inPack(schemeId) {
  return PACK.schemes.includes(schemeId);
}
