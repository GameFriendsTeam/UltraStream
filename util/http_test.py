from flask import Response


def error_400():
	return Response(status=400)

def error_401():
	return Response(status=401)

def error_402():
	return Response(status=402)

def error_403():
	return Response(status=403)

def error_404():
	return Response(status=404)

def error_405():
	return Response(status=405)

def error_406():
	return Response(status=406)

def error_408():
	return Response(status=408)

def error_413():
	return Response(status=413)

def error_414():
	return Response(status=414)

def error_418():
	return Response(status=418)

def error_500():
	return Response(status=500)

def error_501():
	return Response(status=501)

def error_502():
	return Response(status=502)

def error_503():
	return Response(status=503)

def error_504():
	return Response(status=504)

def error_507():
	return Response(status=507)

def error_525():
	return Response(status=525)

def error_526():
	return Response(status=526)