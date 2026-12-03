/** Selection and dispatcher contract shared by the card and its small CI check. */
export const MODES = Object.freeze({
  vacuum_only: "Сухая уборка",
  vacuum_and_mop: "Влажная уборка",
});
export const MAX_TASKS = 10;

export function modeAvailable(robot, mode) {
  return Object.hasOwn(MODES, mode) && Array.isArray(robot?.modes) && robot.modes.includes(mode);
}

export function mapIdentity(robot) {
  const value = robot?.map_id;
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

export function normalizeZone(value) {
  if (!Array.isArray(value) || value.length !== 4 ||
      !value.every((n) => typeof n === "number" && Number.isFinite(n))) {
    throw new Error("Зона должна содержать четыре координаты.");
  }
  const [x0, y0, x1, y1] = value.map(Math.round);
  if (x0 === x1 || y0 === y1) throw new Error("Выберите зону с ненулевой площадью.");
  return [Math.min(x0, x1), Math.min(y0, y1), Math.max(x0, x1), Math.max(y0, y1)];
}

export function baseTask(robot, mode, targetType) {
  if (!/^vacuum\.[a-z0-9_]+$/.test(robot?.entity_id ?? "") || !MODES[mode]) {
    throw new Error("Выберите подключённый пылесос и режим уборки.");
  }
  if (!modeAvailable(robot, mode)) {
    throw new Error("Этот режим сейчас недоступен. Проверьте насадки и состояние пылесоса.");
  }
  const task = {
    robot_entity_id: robot.entity_id,
    cleaning_mode: mode,
    target_type: targetType,
  };
  const identity = mapIdentity(robot);
  if (identity) task.expected_map_id = identity;
  if (targetType !== "all" && !identity) {
    throw new Error("Дождитесь загрузки текущей карты.");
  }
  return task;
}

export function tasksFromSelection(robot, mode, targetType, selection) {
  if (!Array.isArray(selection) || !selection.length || selection.length > MAX_TASKS) {
    throw new Error("Выберите от 1 до 10 комнат или зон.");
  }
  if (!["segments", "zone"].includes(targetType)) {
    throw new Error("Этот тип выбора не поддерживается.");
  }
  const base = baseTask(robot, mode, targetType);
  const rooms = new Set((robot.rooms ?? []).map((room) => Number(room.id)));
  return selection.map((value) => {
    if (targetType === "zone") return { ...base, zone: [normalizeZone(value)] };
    const id = Number(value);
    if (!Number.isInteger(id) || id <= 0 || !rooms.has(id)) {
      throw new Error("Выбранная комната отсутствует на текущей карте.");
    }
    return { ...base, segments: [id] };
  });
}

export function taskIsFresh(task, robots) {
  const robot = robots.find((item) => item.entity_id === task.robot_entity_id);
  if (!robot || !modeAvailable(robot, task.cleaning_mode)) return false;
  if (task.expected_map_id && task.expected_map_id !== mapIdentity(robot)) return false;
  if (task.target_type !== "all" && !task.expected_map_id) return false;
  if (task.target_type === "segments") {
    const ids = new Set((robot.rooms ?? []).map((room) => Number(room.id)));
    return task.segments.every((id) => ids.has(id));
  }
  return true;
}

function outlineFor(room) {
  if (Array.isArray(room.outline) && room.outline.length >= 3 &&
      room.outline.length <= 1000 &&
      room.outline.every((point) => Array.isArray(point) && point.length === 2 &&
        point.every(Number.isFinite))) return room.outline;
  const bounds = [room.x0, room.y0, room.x1, room.y1];
  if (!bounds.every(Number.isFinite)) return null;
  const [x0, y0, x1, y1] = normalizeZone(bounds);
  return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]];
}

export function roomSelections(robot, cameraAttributes) {
  const metadata = cameraAttributes?.rooms ?? {};
  return (robot.rooms ?? []).flatMap((room) => {
    const geometry = metadata[String(room.id)];
    if (!geometry) return [];
    let outline;
    try { outline = outlineFor(geometry); } catch { return []; }
    if (!outline) return [];
    const x = outline.reduce((sum, point) => sum + point[0], 0) / outline.length;
    const y = outline.reduce((sum, point) => sum + point[1], 0) / outline.length;
    return [{
      id: Number(room.id),
      outline,
      label: { text: room.name, x, y, offset_y: 0 },
    }];
  });
}

/** The embedded map can collect selections; it cannot start any HA service. */
export function selectionOnlyHass(hass, collect) {
  return new Proxy(hass, {
    get(target, key) {
      if (key === "callService") {
        return async (domain, service, data, serviceTarget) => {
          if (domain !== "vacuum_voice" || service !== "clean" ||
              data?.dry_run !== true || serviceTarget) {
            throw new Error("Карта может только добавить выбор в план.");
          }
          await collect(data);
        };
      }
      if (key === "callWS") {
        return (message) => {
          if (message?.type === "call_service") {
            return Promise.reject(new Error("Запускайте уборку из списка шагов."));
          }
          return target.callWS(message);
        };
      }
      if (key === "callApi") {
        return (method, ...args) => {
          if (String(method).toUpperCase() !== "GET") {
            return Promise.reject(new Error("Карта доступна только для выбора."));
          }
          return target.callApi(method, ...args);
        };
      }
      const value = Reflect.get(target, key);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}
