ARG BUILD_FROM
FROM $BUILD_FROM

# Tutto da pacchetti Alpine: niente compilazioni, niente OpenCV.
RUN apk add --no-cache python3 py3-numpy py3-pillow py3-paho-mqtt

WORKDIR /app
COPY sevenseg.py calibrate.py run.py ./

CMD ["python3", "-u", "/app/run.py"]
