"""Load the library and the model as Omi does, and have them describe two sounds."""
import ctypes
import math
import random
import sys


class Config(ctypes.Structure):
  _fields_ = [("model", ctypes.c_char_p), ("threads", ctypes.c_int32), ("debug", ctypes.c_int32), ("provider", ctypes.c_char_p)]


lib = ctypes.CDLL(sys.argv[1])


def call(name, result, *takes):
  function = getattr(lib, "SherpaOnnx" + name)
  function.restype, function.argtypes = result, takes
  return function


pointer, number, floats = ctypes.c_void_p, ctypes.c_int32, ctypes.POINTER(ctypes.c_float)
model = call("CreateSpeakerEmbeddingExtractor", pointer, ctypes.POINTER(Config))(
  ctypes.byref(Config(sys.argv[2].encode(), 1, 0, b"cpu")))
assert model, "the model did not load"
size = call("SpeakerEmbeddingExtractorDim", number, pointer)(model)
assert size == 512, size


rate, count = 16000, 32000
chance = random.Random(1)
hum = [sum(math.sin(2 * math.pi * 110 * k * i / rate) / k for k in range(1, 9)) * 0.1 for i in range(count)]
hiss = [chance.uniform(-0.1, 0.1) for _ in range(count)]


def describe(samples):
  sound = (ctypes.c_float * count)(*samples)
  stream = call("SpeakerEmbeddingExtractorCreateStream", pointer, pointer)(model)
  call("OnlineStreamAcceptWaveform", None, pointer, number, floats, number)(stream, rate, sound, count)
  call("OnlineStreamInputFinished", None, pointer)(stream)
  found = call("SpeakerEmbeddingExtractorComputeEmbedding", floats, pointer, pointer)(model, stream)[:size]
  length = math.sqrt(sum(x * x for x in found))
  assert math.isfinite(length) and length > 0, length
  return [x / length for x in found]


first, again, unlike = describe(hum), describe(hum), describe(hiss)
same, other = (sum(a * b for a, b in zip(first, sound)) for sound in (again, unlike))
assert same > 0.999 and other < 0.9, (same, other)
print(f"ok - the same sound scores {same:.3f}, and another {other:.3f}")
