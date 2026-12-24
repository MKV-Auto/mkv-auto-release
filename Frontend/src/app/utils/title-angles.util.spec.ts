import {
  buildAngleGroups,
  hasSelectedAlternateAngle,
  isAlternateAngle,
  titleAngle,
  typeForSelectedAngle,
  unselectedAlternateAngles,
} from './title-angles.util';

describe('title-angles.util (#904)', () => {
  const feature = (angle: number, extra: any = {}) => ({
    title_id: `f${angle}`,
    source_file: '00850.mpls',
    angle,
    duration: 7500,
    type: angle === 1 ? 'movie' : 'ignore',
    ...extra,
  });
  const extra = { title_id: 'x', source_file: '00650.mpls', duration: 300, type: 'extra' };

  it('treats a title without an angle as angle 1', () => {
    expect(titleAngle({})).toBe(1);
    expect(titleAngle({ angle: null })).toBe(1);
    expect(titleAngle({ angle: '3' })).toBe(3);
    expect(isAlternateAngle({ angle: 1 })).toBeFalse();
    expect(isAlternateAngle({ angle: 2 })).toBeTrue();
  });

  it('groups only playlists that have an alternate angle', () => {
    const groups = buildAngleGroups([feature(2), extra, feature(1), feature(3)]);
    expect([...groups.keys()]).toEqual(['00850.mpls']);
    expect(groups.get('00850.mpls')!.titles.map((t) => t.angle)).toEqual([1, 2, 3]);
  });

  it('calls angles alike when length and tracks match', () => {
    const groups = buildAngleGroups([feature(1), feature(2)]);
    expect(groups.get('00850.mpls')!.alike).toBeTrue();
  });

  it('does not call angles alike when their length differs', () => {
    const groups = buildAngleGroups([feature(1), feature(2, { duration: 7400 })]);
    expect(groups.get('00850.mpls')!.alike).toBeFalse();
  });

  it('does not call angles alike when their audio differs', () => {
    const en = [{ stream_type: 'audio', language_code: 'eng' }];
    const fr = [{ stream_type: 'audio', language_code: 'fra' }];
    const groups = buildAngleGroups([feature(1, { streams: en }), feature(2, { streams: fr })]);
    expect(groups.get('00850.mpls')!.alike).toBeFalse();
  });

  it('lists the alternate angles that are not selected', () => {
    const group = buildAngleGroups([feature(1), feature(2), feature(3, { type: 'movie' })]).get('00850.mpls');
    expect(unselectedAlternateAngles(group).map((t) => t.angle)).toEqual([2]);
    expect(unselectedAlternateAngles(undefined)).toEqual([]);
  });

  it('knows when an alternate angle is selected', () => {
    expect(hasSelectedAlternateAngle([feature(1), feature(2)])).toBeFalse();
    expect(hasSelectedAlternateAngle([feature(1), feature(2, { type: 'movie' })])).toBeTrue();
  });

  it('gives a selected angle the type of angle 1', () => {
    const group = buildAngleGroups([feature(1), feature(2)]).get('00850.mpls');
    expect(typeForSelectedAngle(group, 'extra')).toBe('movie');
    const unlabelled = buildAngleGroups([feature(1, { type: '' }), feature(2)]).get('00850.mpls');
    expect(typeForSelectedAngle(unlabelled, 'extra')).toBe('extra');
  });
});
